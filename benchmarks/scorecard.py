# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Build one milestone's scorecard from raw JSON, the same on every run.

    python -m benchmarks.scorecard --milestone private-release-runs \\
        --results realism.json [--results sealed.json --sealed-log runs.jsonl] \\
        [--references refs.json] [--perfbench perfbench.json] \\
        [--accuracy results-gw0.jsonl ...] [--oracle oracle.junit.xml] \\
        --out card.json [--page card.md] [--check card.json]

Inputs are the raw files the runs wrote: realism results (``python -m benchmarks.realism run``),
reference rows measured once with the same scorer, perfbench JSON, the engine's accuracy records
(JSON lines, ``flux-accuracy-result/1``) and the disclosure oracle's JUnit XML. Each line of
``benchmarks/realism/targets.json`` is decided on them under the targets' rule: at least five
seeds, a bootstrap interval over seeds, and a line met only by the interval's bound.

A sealed line is decided only when every sealed results file of the table is one the sealed log
lists as scored (same digest, run number and data digests), only while the table's logged runs
(counted by run number, whatever the event) are within the budget, and over every table the log or
the sealed results name. A results file whose ``complete`` is not true is refused. A sealed line's
numbers are reported to the targets' coarse step and nothing finer, so a scorecard tells a reader whether a
sealed table passed, and little more: the pattern of the reusable holdout and of the Ladder
leaderboard (Dwork et al., Science 349(6248), 2015; Blum and Hardt, ICML 2015).

The standard library only, sorted keys and no clock: rerun on the same files, the scorecard is
the same bytes, which ``--check`` confirms (exit 4 if not).

Exit codes: 0 every computed line met; 3 a line not met or left without a verdict; 2 an input
this script cannot read; 4 ``--check`` found a different scorecard.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from benchmarks.realism import intervals

HERE = Path(__file__).resolve().parent
TARGETS = HERE / "realism" / "targets.json"
EXIT_MET, EXIT_INPUT, EXIT_NOT_MET, EXIT_CHECK = 0, 2, 3, 4
MAX_INPUT_BYTES = 200_000_000


class InputError(ValueError):
    """An input the scorecard cannot read."""


def _read(path: Path) -> bytes:
    path = Path(path)
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise InputError(f"{path.name}: larger than {MAX_INPUT_BYTES} bytes")
    return path.read_bytes()


def _json(data: bytes, name: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise InputError(f"{name}: not JSON ({error})") from None


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _round(value: Optional[float], places: int = 6) -> Optional[float]:
    return None if value is None else round(float(value), places)


def _object(doc: Any, name: str) -> Dict[str, Any]:
    if not isinstance(doc, dict):
        raise InputError(f"{name}: not a JSON object")
    return doc


class Inputs:
    """Every raw input, read once, with the digest of its bytes."""

    def __init__(self) -> None:
        self.listed: List[Dict[str, Any]] = []
        self.tables: Dict[str, Dict[str, Dict[str, Any]]] = {"development": {}, "sealed": {}}
        self.data: Dict[Tuple[str, str], Dict[str, str]] = {}
        #: Every sealed results file of a table: (digest, run number, data digests).
        self.sealed_files: Dict[str, List[Tuple[str, int, Dict[str, str]]]] = {}
        self.sealed_log: Optional[List[Dict[str, Any]]] = None
        self.accuracy: List[Dict[str, Any]] = []
        self.oracle: List[Dict[str, int]] = []
        self.perfbench: List[Dict[str, Any]] = []
        self._from_references: set = set()

    def results(self, path: Path) -> None:
        name_of = Path(path).name
        data = _read(path)
        doc = _object(_json(data, name_of), name_of)
        if doc.get("format") != "realism-results/1" or doc.get("role") not in (
            "development",
            "sealed",
        ):
            raise InputError(f"{name_of}: not realism-results/1")
        if doc.get("complete") is not True:
            raise InputError(f"{name_of}: the run did not finish (complete is not true)")
        role = doc["role"]
        digest = _sha(data)
        tables = _object(doc.get("tables"), f"{name_of} tables")
        self.listed.append({"kind": "results", "role": role, "sha256": digest})
        for name, entry in sorted(tables.items()):
            entry = _object(entry, f"{name_of} table {name}")
            self._merge(role, name, entry, reference=False)
            if role == "sealed":
                self.sealed_files.setdefault(name, []).append(
                    (digest, int(entry.get("sealedRun", 0)), dict(entry.get("dataSha256", {})))
                )

    def references(self, path: Path) -> None:
        name_of = Path(path).name
        data = _read(path)
        doc = _object(_json(data, name_of), name_of)
        if doc.get("format") != "realism-references/1":
            raise InputError(f"{name_of}: not realism-references/1")
        tables = _object(doc.get("tables"), f"{name_of} tables")
        self.listed.append({"kind": "references", "sha256": _sha(data)})
        for name, entry in sorted(tables.items()):
            self._merge("development", name, _object(entry, f"{name_of} table {name}"), True)

    def _merge(self, role: str, name: str, entry: Mapping[str, Any], reference: bool) -> None:
        tables = self.tables[role]
        known = self.data.get((role, name))
        shas = dict(entry.get("dataSha256", {}))
        if known is not None and known != shas:
            raise InputError(f"{name}: two inputs score different data")
        self.data[(role, name)] = shas
        target = tables.setdefault(name, {"methods": {}, "exact": {}})
        if entry.get("exact"):
            target["exact"] = dict(entry["exact"])
        for method, body in entry.get("methods", {}).items():
            body = _object(body, f"{name} method {method}")
            have = target["methods"].get(method)
            if have is None:
                target["methods"][method] = body
                if reference:
                    self._from_references.add((role, name, method))
                continue
            if not (reference and (role, name, method) in self._from_references):
                raise InputError(f"{name}: the method {method} comes from two inputs")
            seeds = dict(have["seeds"])
            for seed, run in body.get("seeds", {}).items():
                if seed in seeds:
                    raise InputError(f"{name}: seed {seed} of {method} comes from two inputs")
                seeds[seed] = run
            target["methods"][method] = {**have, "seeds": seeds}

    def log(self, path: Path) -> None:
        data = _read(path)
        self.listed.append({"kind": "sealedLog", "sha256": _sha(data)})
        entries = []
        for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
            if line.strip():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    raise InputError(f"sealed log line {number}: not JSON") from None
                if not isinstance(entry, dict):
                    raise InputError(f"sealed log line {number}: not a JSON object")
                entries.append(entry)
        self.sealed_log = entries

    def accuracy_records(self, path: Path) -> None:
        data = _read(path)
        self.listed.append({"kind": "accuracy", "sha256": _sha(data)})
        for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                raise InputError(f"{Path(path).name} line {number}: not JSON") from None
            if not isinstance(record, dict):
                raise InputError(f"{Path(path).name} line {number}: not a JSON object")
            if record.get("schema") != "flux-accuracy-result/1":
                raise InputError(f"{Path(path).name} line {number}: not flux-accuracy-result/1")
            self.accuracy.append(record)

    def junit(self, path: Path) -> None:
        data = _read(path)
        head = data[:4096].lower()
        if b"<!doctype" in head or b"<!entity" in data.lower():
            raise InputError(f"{Path(path).name}: a JUnit file with a DOCTYPE or ENTITY is refused")
        try:
            root = ElementTree.fromstring(data)
        except ElementTree.ParseError as error:
            raise InputError(f"{Path(path).name}: not XML ({error})") from None
        counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
        for case in root.iter("testcase"):
            counts["tests"] += 1
            for kind, key in (("failure", "failures"), ("error", "errors"), ("skipped", "skipped")):
                if case.find(kind) is not None:
                    counts[key] += 1
        self.listed.append({"kind": "oracle", "sha256": _sha(data)})
        self.oracle.append(counts)

    def perfbench_json(self, path: Path) -> None:
        data = _read(path)
        doc = _json(data, Path(path).name)
        if not isinstance(doc, dict) or "machine" not in doc:
            raise InputError(f"{Path(path).name}: not a perfbench report")
        self.listed.append({"kind": "perfbench", "sha256": _sha(data)})
        self.perfbench.append(
            {
                "mismatches": len(doc.get("mismatches") or []),
                "problems": len(doc.get("problems") or []),
            }
        )


def _line_seed(base: int, *parts: str) -> int:
    return int.from_bytes(
        hashlib.sha256("/".join([str(base), *parts]).encode("utf-8")).digest()[:8], "big"
    )


def _per_seed(method: Mapping[str, Any], score: str, binning: str) -> List[float]:
    return [float(run["scores"][binning][score]) for _, run in sorted(method["seeds"].items())]


def _rho_problem(method: Mapping[str, Any], rho: Optional[str]) -> Optional[str]:
    if rho is None:
        return None
    ran = {str(run.get("rho")) for run in method["seeds"].values()}
    if ran != {rho}:
        return f"ran at rho {', '.join(sorted(ran))}, the line asks rho {rho}"
    return None


def _coarse(value: float, step: float, op: str) -> float:
    """A sealed bound rounded against its own claim: down for '>=', up for '<='."""
    scaled = value / step
    rounded = math.floor(scaled + 1e-9) if op == ">=" else math.ceil(scaled - 1e-9)
    return round(rounded * step, 10)


def _with_method(handler: Callable[..., Dict[str, Any]], check_seeds: bool) -> Callable[..., Any]:
    """A line kind that reads one method's runs: the method must have run at the line's rho,
    and (for a statistic over seeds) at least the minimum number of seeds."""

    def run(
        self: "Lines",
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
    ) -> Dict[str, Any]:
        method = table["methods"].get(line["method"])
        if method is None:
            return {**out, "verdict": "no verdict", "reason": f"no runs of {line['method']}"}
        problem = _rho_problem(method, line.get("rho"))
        if problem:
            return {**out, "verdict": "no verdict", "reason": problem}
        out = {**out, "seeds": len(method["seeds"])}
        minimum = int(self.rule["minSeeds"])
        if check_seeds and len(method["seeds"]) < minimum:
            return {
                **out,
                "verdict": "no verdict",
                "reason": f"{len(method['seeds'])} seeds, fewer than {minimum}",
            }
        return handler(self, line, out, table, role, threshold, method)

    return run


class Lines:
    def __init__(self, targets: Mapping[str, Any], inputs: Inputs) -> None:
        self.rule = targets["rule"]
        self.inputs = inputs

    def _interval(
        self, samples: Mapping[str, Sequence[float]], statistic: Any, *parts: str
    ) -> Dict[str, float]:
        return intervals.bootstrap(
            samples,
            statistic,
            replicates=int(self.rule["replicates"]),
            seed=_line_seed(int(self.rule["bootstrapSeed"]), *parts),
            level=float(self.rule["level"]),
        )

    def _sealed_problem(self, table: str) -> Optional[str]:
        log = self.inputs.sealed_log
        if log is None:
            return "no sealed log was given"
        files = self.inputs.sealed_files.get(table, [])
        listed = [e for e in log if e.get("table") == table]
        if not files:
            return f"no sealed results for {table}"
        for digest, run, shas in files:
            if not any(
                e.get("event") == "scored"
                and e.get("resultsSha256") == digest
                and e.get("run") == run
                and shas
                and e.get("dataSha256") == shas
                for e in listed
            ):
                return "the results file is not the one the sealed log lists for this table"
        budget = int(self.rule["sealedRunBudget"])
        runs = {e["run"] for e in listed if isinstance(e.get("run"), int)}
        if len(runs) > budget:
            return f"{len(runs)} sealed runs exceed the budget of {budget}"
        return None

    def _sealed_names(self) -> List[str]:
        names = set(self.inputs.tables["sealed"])
        for entry in self.inputs.sealed_log or []:
            if isinstance(entry.get("table"), str):
                names.add(entry["table"])
        return sorted(names)

    def verdicts(self, line: Mapping[str, Any]) -> List[Dict[str, Any]]:
        kind = line["kind"]
        if kind == "accuracy":
            return [self._accuracy(line)]
        if kind == "oracle":
            return [self._oracle(line)]
        if kind == "perfbench":
            return [self._perfbench(line)]
        if kind == "attested":
            return [
                {"id": line["id"], "kind": kind, "verdict": "by hand", "note": line.get("note", "")}
            ]
        role = line.get("role", "development")
        tables = line.get("tables")
        if tables == "sealed":
            names: Sequence[str] = self._sealed_names()
            if not names:
                return [
                    {
                        "id": line["id"],
                        "kind": kind,
                        "verdict": "no verdict",
                        "reason": "no sealed results were given",
                    }
                ]
        elif isinstance(tables, dict):
            names = sorted(tables)
        else:
            names = list(tables or [])
        return [self._table_line(line, role, name) for name in names]

    def _base(self, line: Mapping[str, Any], name: str) -> Dict[str, Any]:
        out = {"id": line["id"], "kind": line["kind"], "table": name}
        for key in ("method", "rho", "score", "binning", "op"):
            if key in line:
                out[key] = line[key]
        return out

    def _table_line(self, line: Mapping[str, Any], role: str, name: str) -> Dict[str, Any]:
        out = self._base(line, name)
        threshold = line.get("threshold")
        if isinstance(line.get("tables"), dict):
            threshold = line["tables"][name]
        if threshold is not None and line["kind"] != "profileDigest":
            out["threshold"] = threshold
        table = self.inputs.tables[role].get(name)
        if table is None:
            return {**out, "verdict": "no verdict", "reason": f"no {role} results for {name}"}
        if role == "sealed":
            problem = self._sealed_problem(name)
            if problem:
                return {**out, "verdict": "no verdict", "reason": problem}
        handler = self._KINDS.get(line["kind"])
        if handler is None:
            raise InputError(f"line {line['id']}: unknown kind {line['kind']!r}")
        return handler(self, line, out, table, role, threshold)

    def _profile_digest(
        self,
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
    ) -> Dict[str, Any]:
        got = table.get("exact", {}).get("exactProfileDigest")
        if got is None:
            return {**out, "verdict": "no verdict", "reason": "no exact profile digest"}
        return {
            **out,
            "verdict": "met" if got == threshold else "not met",
            "observed": got,
            "expected": threshold,
        }

    def _mean(
        self,
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
        method: Dict[str, Any],
    ) -> Dict[str, Any]:
        samples = {"method": _per_seed(method, line["score"], line["binning"])}
        if not all(math.isfinite(value) for value in samples["method"]):
            return {**out, "verdict": "no verdict", "reason": "a score is not finite"}
        found = self._interval(
            samples, lambda v: intervals.mean(v["method"]), line["id"], out["table"]
        )
        return self._verdict(out, found, line["op"], float(threshold), role)

    def _closure(
        self,
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
        method: Dict[str, Any],
    ) -> Dict[str, Any]:
        low = table["methods"].get(line["low"])
        floor = table["methods"].get(line["floor"])
        if low is None or floor is None:
            return {
                **out,
                "verdict": "no verdict",
                "reason": f"no runs of {line['low']} or {line['floor']}",
            }
        if len(low["seeds"]) < int(self.rule["minSeeds"]):
            return {
                **out,
                "verdict": "no verdict",
                "reason": f"{line['low']} has fewer than {self.rule['minSeeds']} seeds",
            }
        samples = {
            "method": _per_seed(method, line["score"], line["binning"]),
            "low": _per_seed(low, line["score"], line["binning"]),
            "floor": _per_seed(floor, line["score"], line["binning"]),
        }
        found = self._interval(
            samples,
            lambda v: intervals.gap_closure("method", "low", "floor", v),
            line["id"],
            out["table"],
        )
        invalid = int(found.get("invalid", 0))
        if invalid or not math.isfinite(found["observed"]):
            return {
                **out,
                "verdict": "no verdict",
                "reason": "the gap between independent and held-out vanishes"
                + (
                    ""
                    if role == "sealed"
                    else f" in {invalid} of {int(self.rule['replicates'])} replicates"
                ),
            }
        return self._verdict(out, found, line["op"], float(threshold), role)

    def _compare(
        self,
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
        method: Dict[str, Any],
    ) -> Dict[str, Any]:
        other = table["methods"].get(line["against"])
        if other is None:
            return {**out, "verdict": "report", "reason": f"no runs of {line['against']}"}
        report = {}
        for each in line["scores"]:
            pair = {}
            for label, source in ((line["method"], method), (line["against"], other)):
                found = self._interval(
                    {"m": _per_seed(source, each, line["binning"])},
                    lambda v: intervals.mean(v["m"]),
                    line["id"],
                    out["table"],
                    each,
                    "mine" if source is method else "theirs",
                )
                pair[label] = {
                    k: _round(v) for k, v in found.items() if k in ("observed", "lower", "upper")
                }
            report[each] = pair
        return {**out, "verdict": "report", "against": line["against"], "report": report}

    def _stage_or_bundle(
        self,
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
        method: Dict[str, Any],
    ) -> Dict[str, Any]:
        values = []
        for _, run in sorted(method["seeds"].items()):
            holder = run["stages"][line["stage"]] if line["kind"] == "stage" else run["bundle"]
            values.append(float(holder[line["measure"]]))
        worst = "max" if line["op"] == "<=" else "min"
        if line.get("aggregate", worst) != worst:
            raise InputError(
                f"line {line['id']}: a {line['op']!r} stage or bundle line reads its worst seed "
                f"({worst})"
            )
        if not all(math.isfinite(value) for value in values):
            return {**out, "verdict": "no verdict", "reason": "a value is not finite"}
        value = max(values) if worst == "max" else min(values)
        ok = value <= float(threshold) if line["op"] == "<=" else value >= float(threshold)
        return {
            **out,
            "verdict": "met" if ok else "not met",
            "observed": _round(value, 3),
            "measure": line.get("measure"),
        }

    def _digests(
        self,
        line: Mapping[str, Any],
        out: Dict[str, Any],
        table: Dict[str, Any],
        role: str,
        threshold: Any,
        method: Dict[str, Any],
    ) -> Dict[str, Any]:
        jobs = [str(j) for j in line["jobs"]]
        checked = [
            run for run in method["seeds"].values() if all(j in run.get("runs", {}) for j in jobs)
        ]
        if not checked:
            return {
                **out,
                "verdict": "no verdict",
                "reason": f"no run was made at --jobs {', '.join(jobs)}",
            }
        for run in checked:
            for j in jobs:
                digests = run["runs"][j]
                outputs = digests.get("outputDigests") if isinstance(digests, dict) else None
                if not (
                    isinstance(digests, dict)
                    and digests.get("runDigest")
                    and isinstance(outputs, dict)
                    and outputs
                    and all(outputs.values())
                ):
                    return {
                        **out,
                        "verdict": "no verdict",
                        "reason": f"a run at --jobs {j} carries no run or output digests",
                    }
        same = all(
            len({json.dumps(run["runs"][j], sort_keys=True) for j in jobs}) == 1 for run in checked
        )
        return {
            **out,
            "verdict": "met" if same else "not met",
            "observed": f"{len(checked)} seed(s) checked",
        }

    _KINDS = {
        "profileDigest": _profile_digest,
        "mean": _with_method(_mean, True),
        "closure": _with_method(_closure, True),
        "compare": _with_method(_compare, True),
        "stage": _with_method(_stage_or_bundle, True),
        "bundle": _with_method(_stage_or_bundle, True),
        "digests": _with_method(_digests, False),
    }

    def _verdict(
        self, out: Dict[str, Any], found: Mapping[str, float], op: str, threshold: float, role: str
    ) -> Dict[str, Any]:
        ok, bound = intervals.met(found, op, threshold)
        if not math.isfinite(bound):
            return {**out, "verdict": "no verdict", "reason": "a score is not finite"}
        out = {**out, "verdict": "met" if ok else "not met"}
        if role == "sealed":
            step = float(self.rule["sealedReportStep"])
            out["bound"] = _coarse(bound, step, op)
            return out
        out.update(
            {
                "observed": _round(found["observed"]),
                "lower": _round(found["lower"]),
                "upper": _round(found["upper"]),
                "bound": _round(bound),
                "tail": _round(found["tail"], 8),
            }
        )
        return out

    def _accuracy(self, line: Mapping[str, Any]) -> Dict[str, Any]:
        records = self.inputs.accuracy
        if not records:
            return {
                "id": line["id"],
                "kind": "accuracy",
                "verdict": "no verdict",
                "reason": "no accuracy record was given",
            }
        counted = [r for r in records if not r.get("knownDefect")]
        failed = [r for r in counted if not r.get("passed")]
        return {
            "id": line["id"],
            "kind": "accuracy",
            "verdict": "met" if counted and not failed else "not met",
            "observed": {
                "records": len(records),
                "knownDefects": len(records) - len(counted),
                "failed": len(failed),
            },
            "failedCases": sorted({f"{r.get('family')}/{r.get('case')}" for r in failed})[:20],
        }

    def _oracle(self, line: Mapping[str, Any]) -> Dict[str, Any]:
        if not self.inputs.oracle:
            return {
                "id": line["id"],
                "kind": "oracle",
                "verdict": "no verdict",
                "reason": "no oracle results were given",
            }
        total = {
            k: sum(c[k] for c in self.inputs.oracle)
            for k in ("tests", "failures", "errors", "skipped")
        }
        ok = total["tests"] > 0 and total["failures"] == total["errors"] == total["skipped"] == 0
        return {
            "id": line["id"],
            "kind": "oracle",
            "verdict": "met" if ok else "not met",
            "observed": total,
        }

    def _perfbench(self, line: Mapping[str, Any]) -> Dict[str, Any]:
        if not self.inputs.perfbench:
            return {
                "id": line["id"],
                "kind": "perfbench",
                "verdict": "no verdict",
                "reason": "no perfbench report was given",
            }
        total = {k: sum(p[k] for p in self.inputs.perfbench) for k in ("mismatches", "problems")}
        return {
            "id": line["id"],
            "kind": "perfbench",
            "verdict": "met" if not any(total.values()) else "not met",
            "observed": total,
        }


def build(targets_path: Path, milestone: str, inputs: Inputs) -> Dict[str, Any]:
    targets_data = _read(targets_path)
    targets = _json(targets_data, Path(targets_path).name)
    if targets.get("format") != "realism-targets/1":
        raise InputError(f"{Path(targets_path).name}: not realism-targets/1")
    if milestone not in targets["milestones"]:
        raise InputError(
            f"no milestone {milestone!r}; the targets name {', '.join(sorted(targets['milestones']))}"
        )
    decider = Lines(targets, inputs)
    lines: List[Dict[str, Any]] = []
    for line in targets["milestones"][milestone]["lines"]:
        lines.extend(decider.verdicts(line))
    computed = [each for each in lines if each["verdict"] in ("met", "not met", "no verdict")]
    if any(each["verdict"] == "no verdict" for each in computed):
        verdict = "incomplete"
    elif any(each["verdict"] == "not met" for each in computed):
        verdict = "not met"
    else:
        verdict = "met"
    return {
        "format": "realism-scorecard/1",
        "milestone": milestone,
        "description": targets["milestones"][milestone].get("description", ""),
        "targetsSha256": _sha(targets_data),
        "rule": targets["rule"],
        "inputs": sorted(inputs.listed, key=lambda each: (each["kind"], each["sha256"])),
        "lines": lines,
        "verdict": verdict,
    }


def page(card: Mapping[str, Any]) -> str:
    """The scorecard as Markdown."""
    out = [
        f"# Scorecard: {card['milestone']}",
        "",
        card["description"],
        "",
        f"Verdict: **{card['verdict']}**. A line is met only by its interval's bound "
        f"({card['rule']['level']:.0%}, {card['rule']['interval']}, at least {card['rule']['minSeeds']} seeds).",
        "",
        "| line | table | statistic | observed | interval | bound | threshold | verdict |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for line in card["lines"]:
        stat = " ".join(str(line[k]) for k in ("method", "score") if k in line) or line["kind"]
        interval = f"{line['lower']} to {line['upper']}" if "lower" in line else ""
        observed = line.get("observed", "")
        if isinstance(observed, dict):
            observed = ", ".join(f"{k} {v}" for k, v in sorted(observed.items()))
        verdict = line["verdict"] + (f" ({line['reason']})" if line.get("reason") else "")
        out.append(
            f"| {line['id']} | {line.get('table', '')} | {stat} | {observed} | {interval} | "
            f"{line.get('bound', '')} | {line.get('op', '')} {line.get('threshold', '')} | {verdict} |"
        )
    reports = [line for line in card["lines"] if line.get("report")]
    if reports:
        out += ["", "## Reported, not gated", ""]
        for line in reports:
            for score, pair in sorted(line["report"].items()):
                cells = "; ".join(
                    f"{m} {v['observed']} ({v['lower']} to {v['upper']})"
                    for m, v in sorted(pair.items())
                )
                out.append(f"- {line['id']}, {line['table']}, {score}: {cells}")
    manual = [line for line in card["lines"] if line["verdict"] == "by hand"]
    if manual:
        out += ["", "## Checked by hand", ""] + [
            f"- {line['id']}: {line['note']}" for line in manual
        ]
    out += ["", "## Inputs", ""] + [
        f"- {i['kind']}{' (' + i['role'] + ')' if 'role' in i else ''}: sha256 {i['sha256']}"
        for i in card["inputs"]
    ]
    out += ["", f"Targets sha256 {card['targetsSha256']}."]
    return "\n".join(out) + "\n"


def _say(text: str) -> None:
    sys.stderr.write(text + "\n")


def _encode(card: Mapping[str, Any]) -> bytes:
    return (json.dumps(card, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    top = argparse.ArgumentParser(
        prog="python -m benchmarks.scorecard",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    top.add_argument("--targets", default=str(TARGETS))
    top.add_argument("--milestone", required=True)
    top.add_argument("--results", action="append", default=[])
    top.add_argument("--references", action="append", default=[])
    top.add_argument("--sealed-log")
    top.add_argument("--accuracy", action="append", default=[])
    top.add_argument("--oracle", action="append", default=[])
    top.add_argument("--perfbench", action="append", default=[])
    top.add_argument("--out")
    top.add_argument("--page")
    top.add_argument("--check", help="a scorecard JSON this run must match byte for byte")
    args = top.parse_args(argv)
    try:
        inputs = Inputs()
        for path in args.results:
            inputs.results(Path(path))
        for path in args.references:
            inputs.references(Path(path))
        if args.sealed_log:
            inputs.log(Path(args.sealed_log))
        for path in args.accuracy:
            inputs.accuracy_records(Path(path))
        for path in args.oracle:
            inputs.junit(Path(path))
        for path in args.perfbench:
            inputs.perfbench_json(Path(path))
        card = build(Path(args.targets), args.milestone, inputs)
    except (InputError, OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        _say(f"refused: {type(error).__name__}: {error}")
        return EXIT_INPUT
    data = _encode(card)
    if args.check:
        try:
            expected = Path(args.check).read_bytes()
        except OSError as error:
            _say(f"refused: {type(error).__name__}: {error}")
            return EXIT_INPUT
        if expected != data:
            _say(f"the scorecard differs from {args.check}")
            return EXIT_CHECK
        _say(f"matched {args.check}: {card['verdict']}")
    if args.out:
        Path(args.out).write_bytes(data)
    if args.page:
        Path(args.page).write_text(page(card), encoding="utf-8")
    _say(f"{card['milestone']}: {card['verdict']}")
    return EXIT_MET if card["verdict"] == "met" else EXIT_NOT_MET


if __name__ == "__main__":
    raise SystemExit(main())
