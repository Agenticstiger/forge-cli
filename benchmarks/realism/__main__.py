# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``python -m benchmarks.realism``: fetch, run and score the realism benchmark.

Run it from the repository root, so the checkout is the only source of code on the path.

    python -m benchmarks.realism fetch --cache CACHE
    python -m benchmarks.realism run --cache CACHE --work WORK --out results.json \\
        --methods holdout,independent,flux-exact,flux-aim --seeds 42-46
    python -m benchmarks.realism score --work WORK --table adult --method mine --seed 1 \\
        --rows synthetic.csv --out mine.json

A sealed manifest (``"role": "sealed"``) needs ``--sealed-log``, and refuses a cache, work
directory or output inside a git checkout. A sealed run appends two lines per table to the log:
``started`` before the table is prepared (its run number, one more than the highest logged for
that table, and the digests of the manifest and archive) and ``scored`` once the results file is
written (the same number, the digests of the data and of the results file), so a scorecard can
tell how often a sealed table was read, even when a run stopped. A sealed run prints no scores.
The log is held under an exclusive lock while a run number is taken and its line appended, and
a run whose number would pass the targets file's ``sealedRunBudget`` (``--targets``) is refused
before any table is read.

The results file is rewritten after each table with ``"complete": false`` and ends with
``"complete": true``; the scorecard reads only a complete file.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from benchmarks.realism import fetch, manifest, pipeline, prepare, score

EXIT_INPUT = 2
PACKAGES = ("data-product-forge", "numpy", "scikit-learn", "duckdb", "opendp", "mbi", "flux-stats")


def _log(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _inside_checkout(path: Path) -> bool:
    for parent in [path.resolve(), *path.resolve().parents]:
        if (parent / ".git").exists():
            return True
    return False


def _tool(given: Optional[str], name: str) -> Path:
    if given:
        path = Path(given).resolve()  # stages run with the work directory as cwd
    else:
        found = shutil.which(name, path=str(Path(sys.executable).parent))
        if not found:
            raise SystemExit(f"no {name} beside {sys.executable}; pass --{name}")
        path = Path(found)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise SystemExit(f"{path}: not an executable file")
    return path


def _versions(fluxsim: Path) -> Dict[str, str]:
    out = {}
    for name in PACKAGES:
        try:
            out[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            out[name] = "absent"
    done = subprocess.run(
        [str(fluxsim), "--version"], capture_output=True, text=True, timeout=120, check=False
    )
    out["flux-sim-engine"] = (
        done.stdout.strip().split()[-1]
        if done.returncode == 0 and done.stdout.strip()
        else "unknown"
    )
    return out


def _prepare(table: manifest.TableSpec, cache: Path, work: Path) -> prepare.Prepared:
    archive = fetch.fetch(table, cache)
    members = {
        key: fetch.read_member(archive, spec, table.name) for key, spec in table.files.items()
    }
    train, holdout = prepare.split(table, members)
    return prepare.write(table, train, holdout, work / table.name / "data")


TARGETS = Path(__file__).resolve().parent / "targets.json"


def _run_budget(path: Path) -> int:
    """The number of runs a gate table may have, from the targets file's rule."""
    try:
        return int(json.loads(path.read_text(encoding="utf-8"))["rule"]["sealedRunBudget"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"{path}: no sealed run budget ({error})") from None


def _sealed_runs(log_path: Path) -> List[Dict[str, Any]]:
    if not log_path.exists():
        return []
    return _parse_log(log_path.read_text(encoding="utf-8"), log_path.name)


def _parse_log(text: str, name: str) -> List[Dict[str, Any]]:
    log_path = Path(name)
    entries = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                raise SystemExit(f"{log_path.name}: line {number} is not JSON") from None
            if not isinstance(entry, dict):
                raise SystemExit(f"{log_path.name}: line {number} is not a JSON object")
            entries.append(entry)
    return entries


def _next_run(entries: Sequence[Dict[str, Any]], table: str) -> int:
    """One more than the highest run number logged for ``table``, whatever the event."""
    runs = [e["run"] for e in entries if e.get("table") == table and isinstance(e.get("run"), int)]
    return 1 + max(runs, default=0)


def _locked_log(log_path: Path, update: Any) -> Any:
    """Run ``update(entries, append)`` with the log held under an exclusive lock, so reading the
    next run number and appending its line happen as one step for every process."""
    import fcntl

    log_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(log_path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        entries = _parse_log(handle.read().decode("utf-8"), log_path.name)

        def append(record: Dict[str, Any]) -> None:
            handle.write((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())

        return update(entries, append)


def _append_log(log_path: Path, record: Dict[str, Any]) -> None:
    _locked_log(log_path, lambda entries, append: append(record))


def _start_sealed_run(log_path: Path, record: Dict[str, Any], budget: int) -> int:
    """Log the ``started`` line of the table's next run and return its number, or refuse when
    that number would pass the budget; nothing of the table has been read at that point."""

    def update(entries: Sequence[Dict[str, Any]], append: Any) -> int:
        number = _next_run(entries, record["table"])
        if number > budget:
            raise SystemExit(
                f"{record['table']}: run {number} would pass the sealed run budget of {budget}; "
                "nothing was read"
            )
        append(dict(record, run=number))
        return number

    return _locked_log(log_path, update)


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_results(out: Path, results: Dict[str, Any]) -> bytes:
    """Write the results file whole or not at all: a temporary file, then a rename."""
    data = (json.dumps(results, indent=1, sort_keys=True) + "\n").encode("utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_name(out.name + ".part")
    temporary.write_bytes(data)
    os.replace(temporary, out)
    return data


def _summary(entry: Dict[str, Any]) -> List[str]:
    lines = []
    for method, body in entry["methods"].items():
        seeds = body["seeds"].values()

        def mean(key: str) -> float:
            values = [each["scores"]["profile"][key] for each in seeds]
            return sum(values) / len(values)

        lines.append(
            f"  {method:<22} V gap {mean('cramerv_gap'):.4f}  MI gap {mean('mi_gap'):.4f}  "
            f"3-way {mean('tvd3_mean'):.4f}  ({len(body['seeds'])} run(s))"
        )
    return lines


def cmd_fetch(args: argparse.Namespace) -> int:
    loaded = manifest.load(Path(args.manifest) if args.manifest else None)
    cache = Path(args.cache)
    if loaded.sealed and _inside_checkout(cache):
        raise SystemExit("a sealed manifest's cache must be outside every git checkout")
    for table in loaded.tables:
        if args.tables and table.name not in args.tables.split(","):
            continue
        path = fetch.fetch(table, cache)
        for spec in table.files.values():
            fetch.read_member(path, spec, table.name)
        _log(f"{table.name}: archive and {len(table.files)} member(s) verified")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    loaded = manifest.load(Path(args.manifest) if args.manifest else None)
    cache, work, out = Path(args.cache), Path(args.work), Path(args.out)
    if loaded.sealed:
        if not args.sealed_log:
            raise SystemExit("a sealed manifest needs --sealed-log")
        for each in (cache, work, out, Path(args.sealed_log)):
            if _inside_checkout(each.parent if not each.exists() else each):
                raise SystemExit(
                    f"{each}: a sealed run keeps everything outside every git checkout"
                )
    recipes = pipeline.load_recipes()
    methods = [m for m in args.methods.split(",") if m]
    unknown = [m for m in methods if m not in pipeline.BUILT_IN and m not in recipes]
    if unknown:
        raise SystemExit(f"unknown method {', '.join(unknown)}; see methods.json")
    for method in methods:
        if method in recipes and recipes[method].get("profile") is None:
            raise SystemExit(
                f"{method}: the recipe has no profile flags yet ({recipes[method].get('note', '')})"
            )
    try:
        seeds = pipeline.seeds_from(args.seeds)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    tools = pipeline.Tools(
        _tool(args.fluid, "fluid"), _tool(args.fluxsim, "fluxsim"), timeout=args.stage_timeout
    )
    names = args.tables.split(",") if args.tables else [t.name for t in loaded.tables]
    results: Dict[str, Any] = {
        "format": "realism-results/1",
        "role": loaded.role,
        "complete": False,
        "manifestSha256": loaded.sha256,
        "methodsSha256": hashlib.sha256(pipeline.RECIPES.read_bytes()).hexdigest(),
        "environment": {
            "python": platform.python_version(),
            "packages": _versions(tools.fluxsim),
            "threads": dict(pipeline.THREADS),
        },
        "seeds": seeds,
        "tables": {},
    }
    log_path = Path(args.sealed_log) if loaded.sealed else None
    numbers: Dict[str, int] = {}
    if log_path is not None:
        budget = _run_budget(Path(args.targets))
        logged = _sealed_runs(log_path)
        for name in names:
            if _next_run(logged, name) > budget:
                raise SystemExit(
                    f"{name}: run {_next_run(logged, name)} would pass the sealed run budget of "
                    f"{budget}; nothing was read"
                )
    for name in names:
        table_spec = loaded.table(name)
        if log_path is not None:
            numbers[name] = _start_sealed_run(
                log_path,
                {
                    "event": "started",
                    "table": name,
                    "at": _now(),
                    "manifestSha256": loaded.sha256,
                    "archiveSha256": table_spec.archive_sha256,
                },
                budget,
            )
        prepared = _prepare(table_spec, cache, work)
        if not loaded.sealed:
            _log(
                f"{name}: {prepared.rows['train']} rows profiled, "
                f"{prepared.rows['holdout']} held out"
            )
        table = pipeline.Table(prepared, tools, work / name)
        entry = pipeline.run_table(
            table, methods, seeds, recipes, rho=args.rho, jobs_check=args.jobs_check, log=_log
        )
        entry["archiveSha256"] = table_spec.archive_sha256
        entry["credit"] = dict(table_spec.credit)
        if name in numbers:
            entry["sealedRun"] = numbers[name]
        results["tables"][name] = entry
        _write_results(out, results)
        if loaded.sealed:
            _log(f"{name}: {len(entry['methods'])} method(s) scored")
        else:
            for line in _summary(entry):
                _log(line)
    results["complete"] = True
    data = _write_results(out, results)
    if log_path is not None:
        digest = hashlib.sha256(data).hexdigest()
        stamp = _now()
        for name, entry in results["tables"].items():
            _append_log(
                log_path,
                {
                    "event": "scored",
                    "table": name,
                    "run": entry["sealedRun"],
                    "at": stamp,
                    "archiveSha256": entry["archiveSha256"],
                    "dataSha256": entry["dataSha256"],
                    "manifestSha256": loaded.sha256,
                    "resultsSha256": digest,
                    "methods": methods,
                    "seeds": seeds,
                },
            )
        _log(f"sealed run logged in {log_path}")
    _log(f"wrote {out}")
    return 0


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cmd_score(args: argparse.Namespace) -> int:
    """Score a CSV of synthetic rows another tool wrote against a prepared table, and write it
    as a ``realism-references/1`` file the scorecard reads with ``--references``."""
    tool = [args.tool_name, args.tool_version, args.licence]
    if any(tool) and not all(tool):
        raise SystemExit("--tool-name, --tool-version and --licence go together")
    data = Path(args.work) / args.table / "data"
    schema = score.Schema.load(data / "schema.json")
    real = score.read_csv(data / "train.csv", schema)
    holdout = score.read_csv(data / "holdout.csv", schema)
    exact = Path(args.work) / args.table / "exact" / "exact.profile.json"
    doc = json.loads(exact.read_text(encoding="utf-8"))
    references = {
        "profile": score.Reference(real, schema, score.profile_binning(doc, schema)),
        "sdmetrics": score.Reference(real, schema, score.sdmetrics_binning(real, schema)),
    }
    rows = score.read_csv(Path(args.rows), schema)
    result = score.score_all(references, rows, holdout, real, schema)
    if args.meta:
        result.update(json.loads(Path(args.meta).read_text(encoding="utf-8")))
    method: Dict[str, Any] = {"seeds": {str(args.seed): result}}
    if all(tool):
        method["tool"] = {
            "name": args.tool_name,
            "version": args.tool_version,
            "licence": args.licence,
        }
    out = {
        "format": "realism-references/1",
        "tables": {
            args.table: {
                "dataSha256": {
                    "train": _file_sha256(data / "train.csv"),
                    "holdout": _file_sha256(data / "holdout.csv"),
                },
                "methods": {args.method: method},
            }
        },
    }
    Path(args.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    _log(f"{args.method} seed {args.seed}: V gap {result['scores']['profile']['cramerv_gap']:.4f}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="python -m benchmarks.realism",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = top.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--manifest", help="a manifest file (default: the committed development manifest)"
    )
    common.add_argument("--tables", help="comma-separated table names (default: every table)")
    f = sub.add_parser("fetch", parents=[common], help="download and verify the archives")
    f.add_argument("--cache", required=True)
    f.set_defaults(run=cmd_fetch)
    r = sub.add_parser("run", parents=[common], help="prepare, run every method and score it")
    r.add_argument("--cache", required=True)
    r.add_argument("--work", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--methods", default="holdout,independent,flux-exact")
    r.add_argument("--seeds", default="42-46")
    r.add_argument("--rho", help="override the recipes' rho")
    r.add_argument(
        "--jobs-check",
        type=int,
        default=0,
        help="also run the first seed at this --jobs and record its digests",
    )
    r.add_argument("--fluid")
    r.add_argument("--fluxsim")
    r.add_argument("--stage-timeout", type=float, default=7200.0)
    r.add_argument("--sealed-log")
    r.add_argument(
        "--targets",
        default=str(TARGETS),
        help="the targets file whose sealed run budget a gate run is held to",
    )
    r.set_defaults(run=cmd_run)
    s = sub.add_parser(
        "score", help="score a CSV of synthetic rows into a realism-references/1 file"
    )
    s.add_argument("--work", required=True)
    s.add_argument("--table", required=True)
    s.add_argument("--method", required=True)
    s.add_argument("--seed", type=int, required=True)
    s.add_argument("--rows", required=True)
    s.add_argument("--meta", help="a JSON object merged into the result (versions, timings)")
    s.add_argument("--tool-name", help="the tool that wrote the rows (with the next two flags)")
    s.add_argument("--tool-version")
    s.add_argument("--licence", help="the tool's licence")
    s.add_argument("--out", required=True)
    s.set_defaults(run=cmd_score)
    return top


def _one_thread() -> Any:
    """Hold the scorer's own numeric libraries to one thread, as every stage is."""
    try:
        from threadpoolctl import threadpool_limits
    except ImportError:  # scikit-learn brings it; without it the default thread count stands
        import contextlib

        return contextlib.nullcontext()
    return threadpool_limits(limits=1)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        with _one_thread():
            return int(args.run(args))
    except (
        manifest.ManifestError,
        fetch.FetchError,
        prepare.PrepareError,
        score.ScoreError,
        pipeline.StageError,
    ) as error:
        _log(f"refused: {error}")
        return EXIT_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
