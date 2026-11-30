# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The run command and the pipeline on a tiny prepared table, with one fake executable standing
in for both ``fluid`` and ``fluxsim``: the stages, the sealed log, partial results and the
``score`` subcommand, with no network and no engine."""

from __future__ import annotations

import copy
import json
import random
import sys
import textwrap

import pytest

from benchmarks import scorecard
from benchmarks.realism import __main__ as cli
from benchmarks.realism import fetch, manifest, pipeline, prepare

from .test_manifest_fetch_prepare import _doc as _garden_doc
from .test_manifest_fetch_prepare import _sha, _write, _zip

FAKE = r"""
import json, pathlib, re, sys

a = sys.argv[1:]


def opt(name):
    return a[a.index(name) + 1] if name in a else None


if a[0] == "--version":
    print("flux-sim-engine 9.9.9")
elif a[:2] == ["init", "ask"]:
    path = pathlib.Path("ask.profile-request.yml")
    if path.exists():
        sys.exit(1)
    path.write_text("request: ask\n")
    print("{}")
elif a[0] == "profile":
    contract = pathlib.Path(a[1])
    table = contract.name.split(".fluid")[0]
    numbers = re.findall(r"- name: (\w+)\n\s+type: INT", contract.read_text())
    stats = [{"definition": "marginalHistogram/1", "bins": ["0", "50", "100"]}]
    doc = {"tables": {table: {"columns": {c: {"statistics": stats} for c in numbers}}}}
    pathlib.Path(opt("--out")).write_text(json.dumps(doc))
elif a[:2] == ["init", "bundle"]:
    bundle = pathlib.Path("bundle")
    bundle.mkdir(exist_ok=True)
    (bundle / "simulation.flux.yml").write_text("spec:\n  seed: 42\n")
    print(json.dumps({"artifacts": {"grade": {"grade": "P1"}}}))
elif a[0] == "run":
    import duckdb

    seed = int(re.search(r"seed: (-?[0-9]+)", pathlib.Path("bundle/simulation.flux.yml").read_text())[1])
    table = next(pathlib.Path(".").glob("*.fluid.yaml")).name.split(".fluid")[0]
    sink = opt("--sink").split(":", 1)[1]
    target = pathlib.Path(sink) / table
    target.mkdir(parents=True, exist_ok=True)
    duckdb.execute(
        f"COPY (SELECT * FROM read_csv('{table}.csv', header=true)) "
        f"TO '{target / 'a.parquet'}' (FORMAT parquet)"
    )
    print(json.dumps({
        "ok": True,
        "artifacts": {
            "plan": {"plan_document": {"seed": seed, "privacyGrade": "P1"}},
            "apply": {"run_digest": "sha256:x"},
            "sinks": {"receipts": [{"exposeId": table, "outputDigest": "sha256:y"}]},
        },
    }))
else:
    sys.exit(9)
"""


def _tool(tmp_path):
    path = tmp_path / "fake-tool"
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE))
    path.chmod(0o755)
    return path


def _rows(n=120):
    rng = random.Random(3)
    lines = ["kind,bed,height,age"]
    for _ in range(n):
        lines.append(
            f"{rng.choice(['fern', 'rose', 'lily'])},{rng.choice(['east', 'west'])},"
            f"{rng.randint(0, 100)},{rng.randint(0, 100)}"
        )
    return ("\n".join(lines) + "\n").encode()


def _manifest(tmp_path, role="development", names=("garden",)):
    data = _rows()
    archive = _zip([("rows.csv", data)])
    credit = _garden_doc()["tables"][0]["credit"]
    tables = []
    for name in names:
        tables.append(
            {
                "name": name,
                "credit": copy.deepcopy(credit),
                "archive": {
                    "url": "https://example.org/rows.archive",
                    "sha256": _sha(archive),
                    "maxBytes": 100000,
                },
                "files": {
                    "rows": {
                        "path": ["rows.csv"],
                        "sha256": _sha(data),
                        "maxBytes": 100000,
                        "format": "csv",
                        "header": True,
                    }
                },
                "split": {"kind": "shuffle", "file": "rows", "seed": 5, "profileShare": 0.5},
                "columns": [
                    {
                        "name": "kind",
                        "source": "kind",
                        "kind": "category",
                        "levels": ["fern", "lily", "rose"],
                    },
                    {
                        "name": "bed",
                        "source": "bed",
                        "kind": "category",
                        "levels": ["east", "west"],
                    },
                    {"name": "height", "source": "height", "kind": "number", "range": [0, 100]},
                    {"name": "age", "source": "age", "kind": "number", "range": [0, 100]},
                ],
                "target": "bed",
            }
        )
    doc = {"format": "realism-manifest/1", "role": role, "tables": tables}
    (tmp_path / "rows.archive").write_bytes(archive)
    return manifest.load(_write(tmp_path, doc, "manifest.json")), tmp_path / "manifest.json"


def _offline(monkeypatch, tmp_path):
    """Prepare from the archive on disk; any fetch is a failure."""

    def prepared(table_spec, cache, work):
        members = {
            key: fetch.read_member(tmp_path / "rows.archive", spec, table_spec.name)
            for key, spec in table_spec.files.items()
        }
        train, holdout = prepare.split(table_spec, members)
        return prepare.write(table_spec, train, holdout, work / table_spec.name / "data")

    def no_network(*args, **kwargs):
        raise AssertionError("the network was used")

    monkeypatch.setattr(cli, "_prepare", prepared)
    monkeypatch.setattr(fetch, "fetch", no_network)


def _argv(tmp_path, manifest_path, out, *more, tables=None):
    tool = str(_tool(tmp_path))
    argv = [
        "run",
        "--manifest",
        str(manifest_path),
        "--cache",
        str(tmp_path / "cache"),
        "--work",
        str(tmp_path / "work"),
        "--out",
        str(out),
        "--fluid",
        tool,
        "--fluxsim",
        tool,
    ]
    return [*argv, *more]


def test_flux_and_run_table_with_fake_tools_twice_in_one_work_dir(tmp_path):
    pytest.importorskip("duckdb")
    pytest.importorskip("sklearn")
    loaded, _ = _manifest(tmp_path)
    spec = loaded.table("garden")
    members = {
        key: fetch.read_member(tmp_path / "rows.archive", each, "garden")
        for key, each in spec.files.items()
    }
    train, holdout = prepare.split(spec, members)
    work = tmp_path / "work" / "garden"
    prepared = prepare.write(spec, train, holdout, work / "data")
    tool = _tool(tmp_path)
    tools = pipeline.Tools(tool, tool, timeout=120)
    recipes = pipeline.load_recipes()
    entries = []
    for _ in range(2):
        table = pipeline.Table(prepared, tools, work)
        entries.append(
            pipeline.run_table(
                table,
                ["holdout", "independent", "flux-exact"],
                [42, 43],
                recipes,
                rho=None,
                jobs_check=2,
                log=lambda text: None,
            )
        )
    exact = entries[1]["methods"]["flux-exact"]["seeds"]
    assert sorted(exact) == ["42", "43"]
    for run in exact.values():
        for binning in run["scores"].values():
            assert all(value == 0 for value in binning.values())
        assert run["grade"] == "P1"
        assert {"init", "run"} <= set(run["stages"])
    first = exact["42"]
    assert "run-jobs-2" in first["stages"]
    assert first["runs"]["1"] == first["runs"]["2"]
    assert entries[0]["exact"]["exactProfileDigest"] == entries[1]["exact"]["exactProfileDigest"]
    assert set(entries[1]["methods"]["independent"]["seeds"]) == {"42", "43"}


def test_the_sealed_log_has_a_started_line_then_a_scored_line_and_counts_runs(
    tmp_path, monkeypatch, capsys
):
    loaded, path = _manifest(tmp_path, role="sealed")
    _offline(monkeypatch, tmp_path)

    def fake(table, methods, seeds, recipes, **kwargs):
        return {
            "exact": {},
            "methods": {"holdout": {"seeds": {"0": {}}}},
            "rows": dict(table.prepared.rows),
            "dataSha256": dict(table.prepared.sha256),
        }

    monkeypatch.setattr(pipeline, "run_table", fake)
    log = tmp_path / "log" / "runs.jsonl"
    out = tmp_path / "first.json"
    argv = _argv(tmp_path, path, out, "--sealed-log", str(log), "--methods", "holdout")
    assert cli.main(argv) == 0
    err = capsys.readouterr().err
    assert "garden: 1 method(s) scored" in err and "V gap" not in err and "rows profiled" not in err
    started, scored = [json.loads(line) for line in log.read_text().splitlines()]
    assert started["event"] == "started" and scored["event"] == "scored"
    assert started["run"] == scored["run"] == 1 and started["table"] == "garden"
    assert started["manifestSha256"] == loaded.sha256
    assert started["archiveSha256"] == loaded.table("garden").archive_sha256 and started["at"]
    assert "resultsSha256" not in started and "dataSha256" not in started
    assert scored["resultsSha256"] == _sha(out.read_bytes())
    result = json.loads(out.read_text())
    assert result["tables"]["garden"]["sealedRun"] == 1 and scored["dataSha256"]
    assert scored["dataSha256"] == result["tables"]["garden"]["dataSha256"]
    # the next run takes one more than the highest number logged, whatever the event
    with log.open("a") as handle:
        handle.write(json.dumps({"event": "started", "table": "garden", "run": 4}) + "\n")
    assert cli.main(_argv(tmp_path, path, tmp_path / "second.json", "--sealed-log", str(log))) == 0
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(e["event"], e["run"]) for e in lines[-2:]] == [("started", 5), ("scored", 5)]
    assert json.loads((tmp_path / "second.json").read_text())["tables"]["garden"]["sealedRun"] == 5
    # the scorecard accepts a complete file only when its log lists it
    inputs = scorecard.Inputs()
    inputs.results(out)
    assert inputs.sealed_files["garden"][0][1] == 1


def test_results_are_written_after_each_table_and_marked_complete_at_the_end(tmp_path, monkeypatch):
    loaded, path = _manifest(tmp_path, role="sealed", names=("garden", "wild"))
    _offline(monkeypatch, tmp_path)
    out = tmp_path / "results.json"
    seen = []

    def fake(table, methods, seeds, recipes, **kwargs):
        if out.exists():
            seen.append(json.loads(out.read_text()))
        if table.name == "wild" and fail:
            raise pipeline.StageError("wild: exit 1")
        return {
            "exact": {},
            "methods": {"holdout": {"seeds": {"0": {}}}},
            "dataSha256": dict(table.prepared.sha256),
        }

    monkeypatch.setattr(pipeline, "run_table", fake)
    argv = _argv(
        tmp_path, path, out, "--sealed-log", str(tmp_path / "runs.jsonl"), "--methods", "holdout"
    )
    fail = True
    assert cli.main(argv) == cli.EXIT_INPUT
    partial = json.loads(out.read_text())
    assert partial["complete"] is False and list(partial["tables"]) == ["garden"]
    with pytest.raises(scorecard.InputError, match="did not finish"):
        scorecard.Inputs().results(out)
    fail = False
    assert cli.main(argv) == 0
    done = json.loads(out.read_text())
    assert done["complete"] is True and sorted(done["tables"]) == ["garden", "wild"]
    assert seen[0]["complete"] is False and list(seen[0]["tables"]) == ["garden"]
    assert not list(tmp_path.glob("*.part"))
    scorecard.Inputs().results(out)


def test_a_method_without_profile_flags_is_refused_before_any_fetch(tmp_path, monkeypatch):
    _, path = _manifest(tmp_path)
    _offline(monkeypatch, tmp_path)
    argv = _argv(tmp_path, path, tmp_path / "r.json", "--methods", "holdout,flux-exact-cliques")
    with pytest.raises(SystemExit, match="flux-exact-cliques: the recipe has no profile flags"):
        cli.main(argv)
    assert not (tmp_path / "cache").exists() and not (tmp_path / "work").exists()


def test_a_tool_given_by_a_relative_path_is_made_absolute(tmp_path, monkeypatch):
    tool = _tool(tmp_path)
    monkeypatch.chdir(tmp_path)
    got = cli._tool(tool.name, "fluid")
    assert got.is_absolute() and got == tool.resolve()
    with pytest.raises(SystemExit, match="not an executable file"):
        cli._tool("absent", "fluid")


@pytest.mark.parametrize("text", ["5-3", "-1", "1,1", "", "1,,2", "a", "-3-5", "1-2-3", "1;2"])
def test_a_bad_seed_list_is_refused_with_its_message(tmp_path, text):
    _, path = _manifest(tmp_path)
    argv = _argv(tmp_path, path, tmp_path / "r.json", f"--seeds={text}")
    with pytest.raises(SystemExit, match="seeds:"):
        cli.main(argv)


def test_seeds_are_non_negative_integers_and_ascending_ranges():
    assert pipeline.seeds_from("42") == [42]
    assert pipeline.seeds_from(" 1 , 3,5 ") == [1, 3, 5]
    assert pipeline.seeds_from("42-46") == [42, 43, 44, 45, 46]
    assert pipeline.seeds_from("7-7") == [7]
    with pytest.raises(ValueError, match="descends"):
        pipeline.seeds_from("5-3")
    with pytest.raises(ValueError, match="repeats"):
        pipeline.seeds_from("1-3,2")


def test_score_writes_a_references_file_the_scorecard_reads(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    pytest.importorskip("sklearn")
    _, path = _manifest(tmp_path)
    _offline(monkeypatch, tmp_path)
    out = tmp_path / "results.json"
    assert cli.main(_argv(tmp_path, path, out, "--methods", "holdout", "--seeds", "1")) == 0
    work = tmp_path / "work"
    data = work / "garden" / "data"
    rows = data / "train.csv"
    mine = tmp_path / "mine.json"
    base = ["score", "--work", str(work), "--table", "garden", "--method", "other"]
    base += ["--rows", str(rows)]
    with pytest.raises(SystemExit, match="go together"):
        cli.main([*base, "--seed", "3", "--out", str(mine), "--tool-name", "x"])
    argv = [*base, "--seed", "3", "--out", str(mine)]
    argv += ["--tool-name", "x", "--tool-version", "1.0", "--licence", "MIT"]
    assert cli.main(argv) == 0
    doc = json.loads(mine.read_text())
    assert doc["format"] == "realism-references/1"
    entry = doc["tables"]["garden"]
    assert entry["dataSha256"] == {
        "train": _sha((data / "train.csv").read_bytes()),
        "holdout": _sha((data / "holdout.csv").read_bytes()),
    }
    method = entry["methods"]["other"]
    assert method["tool"] == {"name": "x", "version": "1.0", "licence": "MIT"}
    assert list(method["seeds"]) == ["3"]
    assert all(v == 0 for v in method["seeds"]["3"]["scores"]["profile"].values())
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((scorecard.HERE / "realism" / "results.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(doc)
    inputs = scorecard.Inputs()
    inputs.results(out)
    inputs.references(mine)
    assert set(inputs.tables["development"]["garden"]["methods"]) == {"holdout", "other"}


def test_a_files_split_parses_only_the_files_it_names(tmp_path):
    loaded, _ = _manifest(tmp_path)
    spec = loaded.table("garden")
    data = _rows()
    train, holdout = prepare.split(spec, {"rows": data, "unused": b"\xff\xfe not text"})
    assert len(train) + len(holdout) == 120


def test_a_source_by_name_without_a_header_is_a_refusal_not_an_assertion():
    with pytest.raises(prepare.PrepareError, match="a source by name needs a header"):
        prepare._position("height", None, 3, "t")


def test_a_gate_run_past_its_budget_is_refused_before_anything_is_read(tmp_path, monkeypatch):
    loaded, path = _manifest(tmp_path, role="sealed")
    _offline(monkeypatch, tmp_path)

    def read(*args, **kwargs):
        raise AssertionError("the gate table was read")

    monkeypatch.setattr(cli, "_prepare", read)
    monkeypatch.setattr(pipeline, "run_table", read)
    log = tmp_path / "log" / "runs.jsonl"
    log.parent.mkdir()
    log.write_text(
        "".join(
            json.dumps({"event": "started", "table": "garden", "run": n}) + "\n"
            for n in range(1, 11)
        )
    )
    before = log.read_bytes()
    out = tmp_path / "eleventh.json"
    with pytest.raises(SystemExit, match="run 11 would pass the sealed run budget of 10"):
        cli.main(_argv(tmp_path, path, out, "--sealed-log", str(log), "--methods", "holdout"))
    assert log.read_bytes() == before and not out.exists()
    # the budget comes from the targets file given
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps({"rule": {"sealedRunBudget": 2}}))
    log.write_text(json.dumps({"event": "scored", "table": "garden", "run": 2}) + "\n")
    with pytest.raises(SystemExit, match="budget of 2"):
        cli.main(_argv(tmp_path, path, out, "--sealed-log", str(log), "--targets", str(targets)))


def test_concurrent_gate_runs_take_distinct_run_numbers(tmp_path, monkeypatch):
    import threading
    import time

    real = cli._next_run

    def slow(entries, table):
        number = real(entries, table)
        time.sleep(0.05)
        return number

    monkeypatch.setattr(cli, "_next_run", slow)
    log = tmp_path / "runs.jsonl"
    taken = []

    def start():
        taken.append(cli._start_sealed_run(log, {"event": "started", "table": "garden"}, 10))

    threads = [threading.Thread(target=start) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(taken) == [1, 2, 3, 4, 5, 6]
    runs = [json.loads(line)["run"] for line in log.read_text().splitlines()]
    assert sorted(runs) == [1, 2, 3, 4, 5, 6]
