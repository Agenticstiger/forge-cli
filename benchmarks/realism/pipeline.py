# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Run each method on a prepared table and score the rows it writes.

Two methods are references the benchmark forms itself: ``holdout``, the held-out real rows (the
floor; its train-on-synthetic AUC is a classifier fitted on the profiled real rows and scored on
the held-out rows, the ceiling a generator can reach, not a classifier fitted on its own test
rows), and ``independent``, every column drawn on its own from the profiled rows (no joint
information). The others are recipes in ``methods.json``: ``fluid profile`` with the recipe's
flags over the engine's own profile request, then ``fluxsim init`` and ``fluxsim run --verify``,
each a subprocess of the executable given, timed by its wall clock and its CPU seconds.

A seed is one independent run of a whole method: the engine's ``Simulation.spec.seed`` for every
recipe, and for a private release also a fresh release (its noise comes from the operating
system and stays in its release record, which this module never reads).
"""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np

from benchmarks.realism import score
from benchmarks.realism.prepare import Prepared

HERE = Path(__file__).resolve().parent
RECIPES = HERE / "methods.json"
BUILT_IN = ("holdout", "independent")

#: One thread for every numeric library a stage loads, so CPU seconds compare across runs.
THREADS = {
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "XLA_FLAGS": "--xla_cpu_multi_thread_eigen=false intra_op_parallelism_threads=1",
}
_SEED_LINE = re.compile(r"(?m)^(  seed: )-?[0-9]+$")


class StageError(RuntimeError):
    """A stage that exited non-zero or ran out of time; its log says why."""


@dataclass
class Tools:
    fluid: Path
    fluxsim: Path
    timeout: float = 7200.0
    env: Dict[str, str] = field(default_factory=dict)

    def environment(self) -> Dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith(("FLUX_", "FLUID_"))}
        base.update(THREADS)
        base.update(self.env)
        return base


def load_recipes(path: Path = RECIPES) -> Dict[str, Dict[str, Any]]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if doc.get("format") != "realism-methods/1":
        raise ValueError(f"{Path(path).name}: not realism-methods/1")
    return dict(doc["methods"])


def stage(name: str, argv: Sequence[str], cwd: Path, tools: Tools) -> Dict[str, Any]:
    """Run one stage; its stdout and stderr go to ``<name>.out`` and ``<name>.err`` in ``cwd``.
    Returns the exit code, wall seconds and CPU seconds (user + system of the child)."""
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.perf_counter()
    with (cwd / f"{name}.out").open("wb") as out, (cwd / f"{name}.err").open("wb") as err:
        try:
            done = subprocess.run(
                list(argv),
                cwd=cwd,
                stdout=out,
                stderr=err,
                env=tools.environment(),
                timeout=tools.timeout,
                check=False,
            )
            code = done.returncode
        except subprocess.TimeoutExpired:
            code = None
    wall = time.perf_counter() - started
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    result = {"exit": code, "wallSeconds": round(wall, 3), "cpuSeconds": round(cpu, 3)}
    if code is None:
        raise StageError(
            f"{name}: no exit within {tools.timeout:.0f} s; see {cwd / (name + '.err')}"
        )
    if code != 0:
        raise StageError(f"{name}: exit {code}; see {cwd / (name + '.err')}")
    return result


def _json_out(cwd: Path, name: str) -> Dict[str, Any]:
    return json.loads((cwd / f"{name}.out").read_text(encoding="utf-8"))


def set_seed(bundle: Path, seed: int) -> None:
    """Write ``seed`` as the bundle's ``Simulation.spec.seed``, the run's effective seed."""
    path = bundle / "simulation.flux.yml"
    text, count = _SEED_LINE.subn(rf"\g<1>{int(seed)}", path.read_text(encoding="utf-8"))
    if count != 1:
        raise StageError(f"{path}: found {count} spec seed lines, not one")
    path.write_text(text, encoding="utf-8")
    import yaml

    if yaml.safe_load(text)["spec"]["seed"] != int(seed):
        raise StageError(f"{path}: the seed did not take")


def bundle_bytes(bundle: Path) -> Dict[str, int]:
    sizes = [p.stat().st_size for p in bundle.rglob("*") if p.is_file() and not p.is_symlink()]
    return {"largestFileBytes": max(sizes, default=0), "totalBytes": sum(sizes)}


def profile_digest(path: Path) -> str:
    """sha256 of the profile's RFC 8785 form without ``_producer`` (which names forge's
    version), so two forge builds that write the same statistics give the same digest."""
    import hashlib

    import rfc8785

    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    doc.pop("_producer", None)
    return hashlib.sha256(rfc8785.dumps(doc)).hexdigest()


class Table:
    """A prepared table with its real rows, held-out rows and score references."""

    def __init__(self, prepared: Prepared, tools: Tools, work: Path) -> None:
        self.prepared = prepared
        self.tools = tools
        self.work = Path(work)
        self.schema = score.Schema.load(prepared.schema)
        self.real = score.read_csv(prepared.train, self.schema)
        self.holdout = score.read_csv(prepared.holdout, self.schema)
        if score.rows_of(self.real) != prepared.rows["train"]:
            raise StageError(
                f"{prepared.table}: read {score.rows_of(self.real)} of {prepared.rows['train']} rows"
            )
        self.exact_dir = self.work / "exact"
        self.exact_profile: Optional[Path] = None
        self.references: Dict[str, score.Reference] = {}

    @property
    def name(self) -> str:
        return self.prepared.table

    def _contract_into(self, cwd: Path) -> Path:
        cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = cwd / self.prepared.contract.name
        shutil.copyfile(self.prepared.contract, target)
        source = cwd / f"{self.name}.csv"
        if not source.exists():
            shutil.copyfile(self.prepared.train, source)
            source.chmod(0o600)
        return target

    def ask_and_profile(self) -> Dict[str, Any]:
        """The engine's profile request and the exact profile, once per table; the exact
        profile's bins are the ``profile`` binning every method is scored on."""
        cwd = self.exact_dir
        if cwd.exists():
            shutil.rmtree(cwd)  # fluxsim init never overwrites a profile request
        contract = self._contract_into(cwd)
        out: Dict[str, Any] = {}
        out["ask"] = stage(
            "ask",
            [str(self.tools.fluxsim), "init", "ask", "--contract", contract.name, "-j"],
            cwd,
            self.tools,
        )
        out["profile"] = stage(
            "profile",
            [
                str(self.tools.fluid),
                "profile",
                contract.name,
                "--request",
                "ask.profile-request.yml",
                "--source",
                f"{self.name}={self.name}.csv",
                "--out",
                "exact.profile.json",
                # the exact reference the scores bin by stays with the benchmark
                "--allow-non-dp-release",
            ],
            cwd,
            self.tools,
        )
        self.exact_profile = cwd / "exact.profile.json"
        doc = json.loads(self.exact_profile.read_text(encoding="utf-8"))
        self.references = {
            "profile": score.Reference(
                self.real, self.schema, score.profile_binning(doc, self.schema)
            ),
            "sdmetrics": score.Reference(
                self.real, self.schema, score.sdmetrics_binning(self.real, self.schema)
            ),
        }
        out["exactProfileDigest"] = profile_digest(self.exact_profile)
        return out

    def score(self, synthetic: score.Values, fit: Optional[score.Values] = None) -> Dict[str, Any]:
        """Every score of ``synthetic``; ``fit`` are the rows the AUC classifier is fitted on
        when they are not ``synthetic`` itself (the held-out reference is fitted on the real rows).
        """
        return score.score_all(
            self.references, synthetic, self.holdout, self.real, self.schema, auc_rows=fit
        )

    def independent(self, seed: int) -> score.Values:
        """Each column drawn with replacement from the profiled rows, one column after another
        with one NumPy generator."""
        rng = np.random.default_rng(seed)
        n = score.rows_of(self.real)
        return {
            name: rng.choice(self.real[name], size=n, replace=True) for name in self.schema.names
        }

    def flux(
        self,
        method: str,
        recipe: Mapping[str, Any],
        seed: int,
        *,
        rho: Optional[str],
        jobs_check: int = 0,
    ) -> Dict[str, Any]:
        """One seed of a ``fluid profile`` recipe through ``fluxsim init`` and ``run --verify``."""
        assert self.exact_profile is not None, "ask_and_profile first"
        cwd = self.work / "runs" / method / f"seed-{seed}"
        if cwd.exists():
            shutil.rmtree(cwd)
        contract = self._contract_into(cwd)
        shutil.copyfile(self.exact_dir / "ask.profile-request.yml", cwd / "ask.profile-request.yml")
        stages: Dict[str, Any] = {}
        flags = [
            str(part).format(
                table=self.name, rho=rho or recipe.get("rho", ""), record="release.json"
            )
            for part in recipe.get("profile", [])
        ]
        if flags:
            stages["profile"] = stage(
                "profile",
                [
                    str(self.tools.fluid),
                    "profile",
                    contract.name,
                    "--request",
                    "ask.profile-request.yml",
                    "--source",
                    f"{self.name}={self.name}.csv",
                    *flags,
                    "--out",
                    "method.profile.json",
                ],
                cwd,
                self.tools,
            )
        else:
            shutil.copyfile(self.exact_profile, cwd / "method.profile.json")
        stages["init"] = stage(
            "init",
            [
                str(self.tools.fluxsim),
                "init",
                "bundle",
                "--contract",
                contract.name,
                "--profile",
                "method.profile.json",
                "-j",
            ],
            cwd,
            self.tools,
        )
        init = _json_out(cwd, "init")
        set_seed(cwd / "bundle", seed)
        runs = {}
        for jobs in [1] + ([jobs_check] if jobs_check > 1 else []):
            name = "run" if jobs == 1 else f"run-jobs-{jobs}"
            stages[name] = stage(
                name,
                [
                    str(self.tools.fluxsim),
                    "run",
                    "bundle",
                    "--verify",
                    "--profile",
                    "method.profile.json",
                    "--state-dir",
                    f"state-{jobs}",
                    "--sink",
                    f"parquet:out-{jobs}",
                    "--jobs",
                    str(jobs),
                    "-j",
                ],
                cwd,
                self.tools,
            )
            report = _json_out(cwd, name)
            if not report.get("ok"):
                raise StageError(
                    f"{method} seed {seed}: the run reports ok false; see {cwd / (name + '.out')}"
                )
            plan = report["artifacts"]["plan"]["plan_document"]
            if plan.get("seed") != seed:
                raise StageError(f"{method} seed {seed}: the plan ran seed {plan.get('seed')}")
            receipts = report["artifacts"]["sinks"]["receipts"]
            runs[str(jobs)] = {
                "runDigest": report["artifacts"]["apply"]["run_digest"],
                "outputDigests": {each["exposeId"]: each["outputDigest"] for each in receipts},
                "privacyGrade": plan.get("privacyGrade"),
            }
        rows = score.read_parquet(cwd / "out-1" / self.name, self.schema)
        result = self.score(rows)
        result.update(
            {
                "stages": stages,
                "bundle": bundle_bytes(cwd / "bundle"),
                "grade": init["artifacts"]["grade"]["grade"],
                "runs": runs,
            }
        )
        if recipe.get("rho") or rho:
            result["rho"] = str(rho or recipe["rho"])
        return result


def run_table(
    table: Table,
    methods: Sequence[str],
    seeds: Sequence[int],
    recipes: Mapping[str, Any],
    *,
    rho: Optional[str],
    jobs_check: int,
    log: Any,
) -> Dict[str, Any]:
    """Every method and seed of one table, as a results ``tables`` entry."""
    entry: Dict[str, Any] = {"exact": table.ask_and_profile(), "methods": {}}
    entry["rows"] = dict(table.prepared.rows)
    entry["dataSha256"] = dict(table.prepared.sha256)
    for method in methods:
        seeds_out: Dict[str, Any] = {}
        if method == "holdout":
            seeds_out["0"] = table.score(table.holdout, fit=table.real)
        elif method == "independent":
            for seed in seeds:
                seeds_out[str(seed)] = table.score(table.independent(seed))
        else:
            if method not in recipes:
                raise StageError(f"no recipe {method!r} in methods.json")
            recipe = recipes[method]
            if recipe.get("profile") is None:
                raise StageError(
                    f"{method}: the recipe has no profile flags yet ({recipe.get('note', '')})"
                )
            for i, seed in enumerate(seeds):
                log(f"{table.name} {method} seed {seed}")
                seeds_out[str(seed)] = table.flux(
                    method, recipe, seed, rho=rho, jobs_check=jobs_check if i == 0 else 0
                )
        entry["methods"][method] = {"seeds": seeds_out}
        log(f"{table.name} {method}: {len(seeds_out)} run(s) scored")
    return entry


MAX_SEEDS = 1000
_SEED_PART = re.compile(r"([0-9]+)(?:-([0-9]+))?")


def seeds_from(text: str) -> List[int]:
    """``42``, ``1,3,5`` or ``42-46``: non-negative integers and ascending ranges, none twice."""
    out: List[int] = []
    for raw in text.split(","):
        part = raw.strip()
        found = _SEED_PART.fullmatch(part)
        if not found:
            raise ValueError(
                f"seeds: {part!r} is not a non-negative integer or an ascending range like 42-46"
            )
        low = int(found.group(1))
        high = int(found.group(2)) if found.group(2) is not None else low
        if high < low:
            raise ValueError(f"seeds: the range {part} descends")
        if high - low >= MAX_SEEDS:
            raise ValueError(f"seeds: the range {part} holds more than {MAX_SEEDS} seeds")
        out.extend(range(low, high + 1))
    if len(set(out)) != len(out):
        raise ValueError("seeds: a seed repeats")
    if len(out) > MAX_SEEDS:
        raise ValueError(f"seeds: more than {MAX_SEEDS} seeds")
    return out
