# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The run's helpers and the scorecard, on synthetic results: every verdict, the sealed log,
the coarse sealed report and the byte-for-byte rerun."""

from __future__ import annotations

import copy
import json
import sys
import textwrap
from pathlib import Path

import pytest

from benchmarks import scorecard
from benchmarks.realism import __main__ as cli
from benchmarks.realism import pipeline


def test_set_seed_rewrites_the_one_spec_seed(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "simulation.flux.yml").write_text(
        "kind: Simulation\nspec:\n  worldRef: w\n  seed: 42\n  emits: []\n"
    )
    pipeline.set_seed(bundle, 7)
    assert "  seed: 7\n" in (bundle / "simulation.flux.yml").read_text()
    (bundle / "simulation.flux.yml").write_text("spec:\n  emits: []\n")
    with pytest.raises(pipeline.StageError, match="found 0"):
        pipeline.set_seed(bundle, 7)


def test_seeds_from_ranges_and_lists():
    assert pipeline.seeds_from("42-46") == [42, 43, 44, 45, 46]
    assert pipeline.seeds_from("1,3,5") == [1, 3, 5]
    with pytest.raises(ValueError, match="repeats"):
        pipeline.seeds_from("1,1")


def test_the_profile_digest_leaves_the_producer_out(tmp_path):
    pytest.importorskip("rfc8785")
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"_producer": "v1", "tables": {"t": 1}}))
    b.write_text(json.dumps({"tables": {"t": 1}, "_producer": "v2"}))
    assert pipeline.profile_digest(a) == pipeline.profile_digest(b)


def _tool(tmp_path, body):
    path = tmp_path / "tool"
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return path


def test_a_stage_records_its_exit_and_times_and_refuses_a_failure(tmp_path):
    tools = pipeline.Tools(
        fluid=_tool(tmp_path, "print('ok')\n"), fluxsim=tmp_path / "unused", timeout=60
    )
    done = pipeline.stage("first", [str(tools.fluid)], tmp_path, tools)
    assert done["exit"] == 0 and done["wallSeconds"] >= 0 and done["cpuSeconds"] >= 0
    assert (tmp_path / "first.out").read_text() == "ok\n"
    failing = pipeline.Tools(
        fluid=_tool(
            tmp_path, "import os, sys\nprint(os.environ['OMP_NUM_THREADS'])\nsys.exit(3)\n"
        ),
        fluxsim=tmp_path / "unused",
    )
    with pytest.raises(pipeline.StageError, match="second: exit 3"):
        pipeline.stage("second", [str(failing.fluid)], tmp_path, failing)
    assert (tmp_path / "second.out").read_text() == "1\n"


def _run(scores, *, rho=None, init_cpu=10.0, largest=1000, runs=None):
    scores = {
        **dict.fromkeys(
            ("tvd1", "tvd2_mean", "tvd2_p90", "tvd3_mean", "cramerv_gap", "mi_gap"), 0.0
        ),
        **scores,
    }
    out = {
        "scores": {"profile": scores, "sdmetrics": scores},
        "rows": 100,
        "tstrAuc": 0.8,
        "stages": {"init": {"cpuSeconds": init_cpu, "wallSeconds": init_cpu, "exit": 0}},
        "bundle": {"largestFileBytes": largest, "totalBytes": largest},
    }
    if rho is not None:
        out["rho"] = rho
    if runs is not None:
        out["runs"] = runs
    return out


def _method(values, **more):
    return {
        "seeds": {
            str(42 + i): _run({"cramerv_gap": v, "tvd2_mean": v, "tvd3_mean": 2 * v}, **more)
            for i, v in enumerate(values)
        }
    }


def _results(role="development", tables=("adult",), aim=(0.024, 0.025, 0.026, 0.0245, 0.0255)):
    digest = {"j1": {"runDigest": "sha256:a", "outputDigests": {"adult": "sha256:b"}}}
    entry = {
        "dataSha256": {"train": "1" * 64, "holdout": "2" * 64},
        "rows": {"train": 100, "holdout": 50},
        "exact": {"exactProfileDigest": "abc"},
        "methods": {
            "holdout": {
                "seeds": {"0": _run({"cramerv_gap": 0.006, "tvd2_mean": 0.01, "tvd3_mean": 0.03})}
            },
            "independent": _method([0.120, 0.121, 0.1205, 0.1195, 0.1210]),
            "flux-aim": _method(
                list(aim), rho="1", runs={"1": digest["j1"], "4": copy.deepcopy(digest["j1"])}
            ),
        },
    }
    return {
        "format": "realism-results/1",
        "role": role,
        "complete": True,
        "tables": {t: copy.deepcopy(entry) for t in tables},
    }


def _targets(tmp_path, lines, budget=10):
    doc = {
        "format": "realism-targets/1",
        "rule": {
            "minSeeds": 5,
            "level": 0.95,
            "interval": "percentile, expanded",
            "replicates": 2000,
            "bootstrapSeed": 1,
            "metBy": "bound",
            "sealedRunBudget": budget,
            "sealedReportStep": 0.01,
        },
        "milestones": {"m": {"description": "a test milestone", "lines": lines}},
    }
    path = tmp_path / "targets.json"
    path.write_text(json.dumps(doc))
    return path


def _card(tmp_path, lines, *results, log=None, budget=10):
    inputs = scorecard.Inputs()
    for i, doc in enumerate(results):
        path = tmp_path / f"r{i}.json"
        path.write_text(json.dumps(doc, sort_keys=True))
        inputs.results(path)
    if log is not None:
        path = tmp_path / "runs.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in log))
        inputs.log(path)
    return scorecard.build(_targets(tmp_path, lines, budget), "m", inputs)


MEAN = {
    "id": "v",
    "role": "development",
    "tables": {"adult": 0.030},
    "kind": "mean",
    "method": "flux-aim",
    "rho": "1",
    "score": "cramerv_gap",
    "binning": "profile",
    "op": "<=",
}


def test_a_mean_line_is_met_by_its_upper_bound(tmp_path):
    card = _card(tmp_path, [MEAN], _results())
    (line,) = card["lines"]
    assert line["verdict"] == "met" and line["bound"] == line["upper"] <= 0.030
    assert card["verdict"] == "met"
    tight = dict(MEAN, tables={"adult": 0.0252})
    assert _card(tmp_path, [tight], _results())["lines"][0]["verdict"] == "not met"


def test_too_few_seeds_and_another_rho_give_no_verdict(tmp_path):
    short = _results(aim=(0.02, 0.02, 0.02, 0.02))
    assert "fewer than 5" in _card(tmp_path, [MEAN], short)["lines"][0]["reason"]
    other = dict(MEAN, rho="0.25")
    card = _card(tmp_path, [other], _results())
    assert card["lines"][0]["verdict"] == "no verdict" and "rho" in card["lines"][0]["reason"]
    assert card["verdict"] == "incomplete"


CLOSURE = {
    "id": "c",
    "role": "sealed",
    "tables": "sealed",
    "kind": "closure",
    "method": "flux-aim",
    "rho": "1",
    "score": "cramerv_gap",
    "binning": "profile",
    "low": "independent",
    "floor": "holdout",
    "op": ">=",
    "threshold": 0.40,
}


def _sealed_log(tmp_path, doc, run=1, extra=0):
    data = (json.dumps(doc, sort_keys=True)).encode()
    import hashlib

    entry = {
        "event": "scored",
        "table": "adult",
        "run": run,
        "resultsSha256": hashlib.sha256(data).hexdigest(),
        "dataSha256": doc["tables"]["adult"]["dataSha256"],
    }
    return [dict(entry, run=i + 1, resultsSha256="0" * 64) for i in range(extra)] + [entry]


def test_a_sealed_line_needs_its_log_entry_and_reports_only_a_coarse_bound(tmp_path):
    doc = _results(role="sealed")
    doc["tables"]["adult"]["sealedRun"] = 1
    card = _card(tmp_path, [CLOSURE], doc, log=_sealed_log(tmp_path, doc))
    (line,) = card["lines"]
    assert line["verdict"] == "met"
    assert set(line) >= {"bound", "verdict"} and "lower" not in line and "observed" not in line
    assert line["bound"] == round(line["bound"], 2)
    # no log, or a log that lists another file, gives no verdict
    assert _card(tmp_path, [CLOSURE], doc)["lines"][0]["reason"] == "no sealed log was given"
    stranger = _sealed_log(tmp_path, doc)
    stranger[0]["resultsSha256"] = "f" * 64
    assert "not the one" in _card(tmp_path, [CLOSURE], doc, log=stranger)["lines"][0]["reason"]


def test_a_sealed_table_past_its_run_budget_gives_no_verdict(tmp_path):
    doc = _results(role="sealed")
    doc["tables"]["adult"]["sealedRun"] = 3
    log = _sealed_log(tmp_path, doc, run=3, extra=2)
    assert _card(tmp_path, [CLOSURE], doc, log=log, budget=3)["lines"][0]["verdict"] == "met"
    card = _card(tmp_path, [CLOSURE], doc, log=log, budget=2)
    assert "exceed the budget of 2" in card["lines"][0]["reason"]


def _logged(doc, table="adult", run=1):
    import hashlib

    return {
        "event": "scored",
        "table": table,
        "run": run,
        "resultsSha256": hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest(),
        "dataSha256": doc["tables"][table]["dataSha256"],
    }


def test_every_sealed_results_file_needs_a_log_entry_whatever_the_order(tmp_path):
    a = _results(role="sealed", aim=(0.02,) * 5)
    b = _results(role="sealed")
    a["tables"]["adult"]["sealedRun"] = 1
    b["tables"]["adult"]["sealedRun"] = 2
    del a["tables"]["adult"]["methods"]["independent"], a["tables"]["adult"]["methods"]["holdout"]
    del b["tables"]["adult"]["methods"]["flux-aim"]
    a["tables"]["adult"]["methods"]["flux-aim"] = _method([0.001] * 5, rho="1")
    log = [_logged(b, run=2)]
    for order in ((a, b), (b, a)):
        card = _card(tmp_path, [CLOSURE], *order, log=log)
        (line,) = card["lines"]
        assert line["verdict"] == "no verdict" and "not the one" in line["reason"]
        assert card["verdict"] == "incomplete"
    both = _card(tmp_path, [CLOSURE], a, b, log=[_logged(a, run=1), _logged(b, run=2)])
    assert both["lines"][0]["verdict"] == "met"
    started = [dict(_logged(b, run=2), event="started")]
    card = _card(tmp_path, [CLOSURE], b, log=started)
    assert "not the one" in card["lines"][0]["reason"]


def test_a_sealed_line_covers_every_table_the_log_names(tmp_path):
    doc = _results(role="sealed")
    doc["tables"]["adult"]["sealedRun"] = 1
    log = [_logged(doc), dict(_logged(doc), table="bank", event="started")]
    card = _card(tmp_path, [CLOSURE], doc, log=log)
    got = {line["table"]: line for line in card["lines"]}
    assert got["adult"]["verdict"] == "met"
    assert got["bank"]["verdict"] == "no verdict"
    assert got["bank"]["reason"] == "no sealed results for bank"


def test_the_budget_counts_distinct_run_numbers_not_lines(tmp_path):
    doc = _results(role="sealed")
    doc["tables"]["adult"]["sealedRun"] = 2
    log = [dict(_logged(doc, run=1), event="started"), dict(_logged(doc, run=2), event="started")]
    log.append(_logged(doc, run=2))
    assert _card(tmp_path, [CLOSURE], doc, log=log, budget=2)["lines"][0]["verdict"] == "met"
    card = _card(tmp_path, [CLOSURE], doc, log=log, budget=1)
    assert "2 sealed runs exceed the budget of 1" in card["lines"][0]["reason"]


def test_a_vanishing_gap_gives_no_verdict_and_leaves_other_lines_decided(tmp_path):
    results = _results()
    methods = results["tables"]["adult"]["methods"]
    methods["independent"] = _method([0.05, 0.06, 0.04, 0.07, 0.05])
    methods["holdout"] = {"seeds": {"0": _run({"cramerv_gap": 0.049})}}
    closure = dict(CLOSURE, role="development", tables=["adult"])
    card = _card(tmp_path, [closure, MEAN], results)
    first, second = card["lines"]
    assert first["verdict"] == "no verdict"
    assert "the gap between independent and held-out vanishes in " in first["reason"]
    assert " of 2000 replicates" in first["reason"]
    assert second["verdict"] == "met"


def test_an_unfinished_results_file_is_refused(tmp_path):
    doc = _results()
    doc["complete"] = False
    path = tmp_path / "r.json"
    path.write_text(json.dumps(doc))
    with pytest.raises(scorecard.InputError, match="did not finish"):
        scorecard.Inputs().results(path)
    del doc["complete"]
    path.write_text(json.dumps(doc))
    with pytest.raises(scorecard.InputError, match="did not finish"):
        scorecard.Inputs().results(path)


def test_inputs_that_are_not_objects_are_refused(tmp_path):
    for method, text in (
        ("results", "[1]"),
        ("references", "3"),
        ("perfbench_json", "[]"),
        ("accuracy_records", "[1]\n"),
        ("log", "[1]\n"),
    ):
        path = tmp_path / "x.json"
        path.write_text(text)
        with pytest.raises(scorecard.InputError):
            getattr(scorecard.Inputs(), method)(path)
    path.write_text(json.dumps({"format": "realism-results/1", "role": "development"}))
    with pytest.raises(scorecard.InputError):
        scorecard.Inputs().results(path)


def test_the_command_exits_two_on_a_missing_check_file_and_a_list_input(tmp_path):
    results = tmp_path / "results.json"
    results.write_text(json.dumps(_results()))
    targets = _targets(tmp_path, [MEAN])
    argv = ["--targets", str(targets), "--milestone", "m", "--results", str(results)]
    assert scorecard.main([*argv, "--check", str(tmp_path / "absent.json")]) == scorecard.EXIT_INPUT
    results.write_text("[]")
    assert scorecard.main(argv) == scorecard.EXIT_INPUT


def test_reference_files_of_one_method_merge_their_seeds(tmp_path):
    def refs(seed):
        body = _run({"cramerv_gap": 0.04})
        return {
            "format": "realism-references/1",
            "tables": {
                "adult": {
                    "dataSha256": {"train": "1" * 64, "holdout": "2" * 64},
                    "methods": {"tool-x": {"seeds": {str(seed): body}}},
                }
            },
        }

    inputs = scorecard.Inputs()
    for name, seed in (("a", 1), ("b", 2)):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(refs(seed)))
        inputs.references(path)
    assert set(inputs.tables["development"]["adult"]["methods"]["tool-x"]["seeds"]) == {"1", "2"}
    path.write_text(json.dumps(refs(1)))
    with pytest.raises(scorecard.InputError, match="seed 1 of tool-x"):
        inputs.references(path)


def test_the_coarse_bound_rounds_against_its_claim():
    assert scorecard._coarse(0.4199, 0.01, ">=") == 0.41
    assert scorecard._coarse(0.42, 0.01, ">=") == 0.42
    assert scorecard._coarse(0.0301, 0.01, "<=") == 0.04


def test_stage_bundle_digest_and_profile_lines(tmp_path):
    lines = [
        {
            "id": "s",
            "tables": ["adult"],
            "kind": "stage",
            "method": "flux-aim",
            "stage": "init",
            "measure": "cpuSeconds",
            "aggregate": "max",
            "op": "<=",
            "threshold": 60,
        },
        {
            "id": "b",
            "tables": ["adult"],
            "kind": "bundle",
            "method": "flux-aim",
            "measure": "largestFileBytes",
            "aggregate": "max",
            "op": "<=",
            "threshold": 999,
        },
        {"id": "d", "tables": ["adult"], "kind": "digests", "method": "flux-aim", "jobs": [1, 4]},
        {"id": "p", "tables": {"adult": "abc"}, "kind": "profileDigest"},
    ]
    card = _card(tmp_path, lines, _results())
    assert [(line["id"], line["verdict"]) for line in card["lines"]] == [
        ("s", "met"),
        ("b", "not met"),
        ("d", "met"),
        ("p", "met"),
    ]


def test_accuracy_and_oracle_inputs(tmp_path):
    records = tmp_path / "results-gw0.jsonl"
    records.write_text(
        "\n".join(
            json.dumps(
                {
                    "schema": "flux-accuracy-result/1",
                    "family": "f",
                    "case": c,
                    "passed": p,
                    "knownDefect": k,
                }
            )
            for c, p, k in (("a", True, False), ("b", False, True))
        )
        + "\n"
    )
    junit = tmp_path / "oracle.xml"
    junit.write_text(
        '<testsuites><testsuite><testcase name="a"/><testcase name="b"/></testsuite></testsuites>'
    )
    inputs = scorecard.Inputs()
    inputs.accuracy_records(records)
    inputs.junit(junit)
    lines = [
        {"id": "acc", "kind": "accuracy"},
        {"id": "or", "kind": "oracle"},
        {"id": "j", "kind": "attested", "note": "checked by hand"},
    ]
    card = scorecard.build(_targets(tmp_path, lines), "m", inputs)
    assert [(line["id"], line["verdict"]) for line in card["lines"]] == [
        ("acc", "met"),
        ("or", "met"),
        ("j", "by hand"),
    ]
    assert card["verdict"] == "met"
    hostile = tmp_path / "hostile.xml"
    hostile.write_text('<!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites>&a;</testsuites>')
    with pytest.raises(scorecard.InputError, match="DOCTYPE or ENTITY"):
        scorecard.Inputs().junit(hostile)


def test_two_inputs_for_one_method_or_different_data_are_refused(tmp_path):
    inputs = scorecard.Inputs()
    first = tmp_path / "a.json"
    first.write_text(json.dumps(_results()))
    inputs.results(first)
    with pytest.raises(scorecard.InputError, match="from two inputs"):
        inputs.results(first)
    other = _results()
    other["tables"]["adult"]["dataSha256"]["train"] = "3" * 64
    refs = {
        "format": "realism-references/1",
        "tables": {
            "adult": {
                "dataSha256": other["tables"]["adult"]["dataSha256"],
                "methods": {"tool-x": _method([0.05] * 5)},
            }
        },
    }
    path = tmp_path / "refs.json"
    path.write_text(json.dumps(refs))
    with pytest.raises(scorecard.InputError, match="different data"):
        inputs.references(path)


def test_the_command_rebuilds_its_own_scorecard_byte_for_byte(tmp_path):
    results = tmp_path / "results.json"
    results.write_text(json.dumps(_results()))
    targets = _targets(tmp_path, [MEAN])
    out, page = tmp_path / "card.json", tmp_path / "card.md"
    argv = ["--targets", str(targets), "--milestone", "m", "--results", str(results)]
    assert scorecard.main([*argv, "--out", str(out), "--page", str(page)]) == scorecard.EXIT_MET
    assert "| v | adult |" in page.read_text()
    assert scorecard.main([*argv, "--check", str(out)]) == scorecard.EXIT_MET
    out.write_text(out.read_text().replace('"met"', '"not met"', 1))
    assert scorecard.main([*argv, "--check", str(out)]) == scorecard.EXIT_CHECK
    assert (
        scorecard.main(
            ["--targets", str(targets), "--milestone", "nope", "--results", str(results)]
        )
        == scorecard.EXIT_INPUT
    )


def test_the_committed_targets_name_both_milestones_and_only_known_kinds():
    doc = json.loads(scorecard.TARGETS.read_text())
    assert set(doc["milestones"]) == {"private-release-runs", "clique-account"}
    kinds = {line["kind"] for m in doc["milestones"].values() for line in m["lines"]}
    assert kinds <= {
        "mean",
        "closure",
        "stage",
        "bundle",
        "digests",
        "profileDigest",
        "accuracy",
        "oracle",
        "attested",
        "compare",
        "perfbench",
    }
    sealed = [
        line
        for m in doc["milestones"].values()
        for line in m["lines"]
        if line.get("role") == "sealed"
    ]
    assert {(line["method"], line["rho"], line["threshold"]) for line in sealed} == {
        ("flux-aim", "1", 0.40),
        ("flux-exact-cliques", "0.25", 0.50),
    }
    assert doc["rule"]["minSeeds"] >= 5 and doc["rule"]["level"] == 0.95


def test_a_sealed_run_refuses_a_work_directory_inside_a_checkout(tmp_path, monkeypatch):
    doc = json.loads((Path(cli.__file__).parent / "datasets.json").read_text(encoding="utf-8"))
    doc["role"] = "sealed"
    sealed = tmp_path / "sealed.json"
    sealed.write_text(json.dumps(doc))
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    base = [
        "run",
        "--manifest",
        str(sealed),
        "--cache",
        str(outside / "c"),
        "--out",
        str(outside / "r.json"),
    ]
    with pytest.raises(SystemExit, match="needs --sealed-log"):
        cli.main([*base, "--work", str(outside / "w")])
    with pytest.raises(SystemExit, match="outside every git checkout"):
        cli.main(
            [*base, "--work", str(checkout / "w"), "--sealed-log", str(outside / "runs.jsonl")]
        )


FIXTURE = Path(__file__).parent / "fixtures" / "references.json"


def test_the_reference_fixture_and_a_results_file_match_the_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((scorecard.HERE / "realism" / "results.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(
        json.loads(FIXTURE.read_text(encoding="utf-8"))
    )
    results = _results()
    results.update(manifestSha256="0" * 64, environment={}, seeds=[42, 43, 44, 45, 46])
    jsonschema.Draft202012Validator(schema).validate(results)


def test_reference_rows_compare_beside_a_method(tmp_path):
    inputs = scorecard.Inputs()
    inputs.references(FIXTURE)
    results = _results(tables=("garden",))
    path = tmp_path / "r.json"
    path.write_text(json.dumps(results))
    inputs.results(path)
    line = {
        "id": "cmp",
        "tables": ["garden"],
        "kind": "compare",
        "method": "flux-aim",
        "against": "tool-a",
        "scores": ["cramerv_gap"],
        "binning": "profile",
    }
    card = scorecard.build(_targets(tmp_path, [line]), "m", inputs)
    (got,) = card["lines"]
    assert got["verdict"] == "report"
    assert got["report"]["cramerv_gap"]["tool-a"]["observed"] == pytest.approx(0.042)
    assert card["verdict"] == "met"


STAGE = {
    "id": "s",
    "tables": ["adult"],
    "kind": "stage",
    "method": "flux-aim",
    "stage": "init",
    "measure": "cpuSeconds",
    "aggregate": "max",
    "op": "<=",
    "threshold": 60,
}


def test_a_stage_or_bundle_line_needs_the_minimum_seeds(tmp_path):
    bundle = dict(STAGE, id="b", kind="bundle", measure="largestFileBytes", threshold=10**9)
    bundle.pop("stage")
    card = _card(tmp_path, [STAGE, bundle], _results(aim=(0.024, 0.025, 0.026, 0.0245)))
    assert [line["verdict"] for line in card["lines"]] == ["no verdict", "no verdict"]


def test_a_stage_line_reads_the_largest_seed_and_nothing_else(tmp_path):
    with pytest.raises(scorecard.InputError, match="worst seed"):
        _card(tmp_path, [dict(STAGE, aggregate="mean")], _results())


def test_a_score_that_is_not_finite_gives_no_verdict(tmp_path):
    card = _card(tmp_path, [MEAN], _results(aim=(0.024, float("nan"), 0.026, 0.0245, 0.0255)))
    (line,) = card["lines"]
    assert line["verdict"] == "no verdict"
    assert line["reason"] == "a score is not finite"


def test_a_sealed_file_and_log_entry_without_data_digests_do_not_match(tmp_path):
    doc = _results(role="sealed")
    doc["tables"]["adult"]["sealedRun"] = 1
    doc["tables"]["adult"]["dataSha256"] = {}
    card = _card(tmp_path, [CLOSURE], doc, log=_sealed_log(tmp_path, doc))
    assert "not the one" in card["lines"][0]["reason"]


def test_a_stage_value_that_is_not_finite_gives_no_verdict_wherever_it_falls(tmp_path):
    doc = _results()
    doc["tables"]["adult"]["methods"]["flux-aim"]["seeds"]["44"]["stages"]["init"]["cpuSeconds"] = (
        float("nan")
    )
    (line,) = _card(tmp_path, [STAGE], doc)["lines"]
    assert line["verdict"] == "no verdict" and line["reason"] == "a value is not finite"


def test_a_greater_or_equal_stage_line_reads_its_smallest_seed(tmp_path):
    doc = _results()
    doc["tables"]["adult"]["methods"]["flux-aim"]["seeds"]["44"]["stages"]["init"][
        "cpuSeconds"
    ] = 3.0
    floor = dict(STAGE, op=">=", threshold=5)
    floor.pop("aggregate")
    (line,) = _card(tmp_path, [floor], doc)["lines"]
    assert line["verdict"] == "not met" and line["observed"] == 3.0
    with pytest.raises(scorecard.InputError, match="worst seed"):
        _card(tmp_path, [dict(floor, aggregate="max")], doc)


def test_a_digests_line_refuses_runs_without_digests(tmp_path):
    digests = {
        "id": "d",
        "tables": ["adult"],
        "kind": "digests",
        "method": "flux-aim",
        "jobs": [1, 4],
    }
    for empty in ({}, {"runDigest": "", "outputDigests": {}}, {"runDigest": "sha256:a"}):
        doc = _results()
        for run in doc["tables"]["adult"]["methods"]["flux-aim"]["seeds"].values():
            run["runs"] = {"1": dict(empty), "4": dict(empty)}
        (line,) = _card(tmp_path, [digests], doc)["lines"]
        assert line["verdict"] == "no verdict", empty
        assert "no run or output digests" in line["reason"]


def test_a_sealed_reason_carries_no_count_drawn_from_the_rows(tmp_path):
    doc = _results(role="sealed")
    doc["tables"]["adult"]["sealedRun"] = 1
    independent = doc["tables"]["adult"]["methods"]["independent"]["seeds"]
    for run in independent.values():
        run["scores"]["profile"]["cramerv_gap"] = 0.006
    (line,) = _card(tmp_path, [CLOSURE], doc, log=_sealed_log(tmp_path, doc))["lines"]
    assert line["verdict"] == "no verdict"
    assert line["reason"] == "the gap between independent and held-out vanishes"
