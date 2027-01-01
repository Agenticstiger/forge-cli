# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Places where a command did something else than its documentation says, each run as a person
would run it: a required extension, a script the contract never names, the messages about
rejected records and failed streams, quality rules on AWS and Snowflake, streams that are paths,
an SQL build without SQL, an ``enum`` column and a CSV without rows."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import _open_names
from fluid_build.cli import main

PREVIEW = "0.8.0-preview.1"
APPLY = ["apply", "contract.fluid.yaml", "--yes", "--mode", "amend-and-build"]
SCRIPT = "open('RAN', 'w').write('1')\n"


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project, with HOME outside it."""
    pytest.importorskip("duckdb")
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    return tmp_path / "work"


def contract(version: str = PREVIEW, **expose_contract: Any) -> Dict[str, Any]:
    """A garden shop's sales, built by inline SQL."""
    schema = expose_contract.pop("schema", [{"name": "sale_id", "type": "string"}])
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.shop.sales",
        "name": "Garden shop sales",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden-shop"}},
        "exposes": [
            {
                "exposeId": "sales",
                "kind": "table",
                "contract": {"schema": schema, **expose_contract},
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/sales.csv"},
                },
            }
        ],
        "builds": [
            {
                "id": "make",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 'a' AS sale_id"},
                "outputs": ["sales"],
            }
        ],
    }


def acquisition(
    streams: List[str], *, path: str = "out/sales.csv", gates: Any = None
) -> Dict[str, Any]:
    document = contract("0.7.6", schema=[{"name": "id", "type": "integer"}])
    document["exposes"][0]["binding"]["location"]["path"] = path
    properties: Dict[str, Any] = {
        "source": {
            "kind": "filesystem",
            "mode": "full_refresh",
            "reader": {"format": "csv"},
            "streams": streams,
        },
        "sink": {"format": "csv"},
    }
    if gates:
        properties["quality"] = {"gates": gates, "onError": "route_to_dlq"}
    document["builds"] = [
        {
            "id": "load",
            "pattern": "acquisition",
            "engine": "duckdb",
            "properties": properties,
            "outputs": ["sales"],
        }
    ]
    return document


def write(document: Dict[str, Any]) -> None:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(document, sort_keys=False))


def put(path: str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


def validated(capsys: pytest.CaptureFixture[str], *flags: str) -> Any:
    capsys.readouterr()
    code = main(["validate", "contract.fluid.yaml", "--offline", "--format", "json", *flags])
    out = capsys.readouterr().out
    return code, json.loads(out[out.index("{") :]).get("issues", [])


def said(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> str:
    out = capsys.readouterr()
    return " ".join((out.out + out.err + caplog.text).split())


class TestARequiredExtensionNobodyKnows:
    def _document(self, version: str) -> Dict[str, Any]:
        document = contract(version)
        document["extensions"] = {"x-garden-rules": {"level": 1}}
        document["requiredExtensions"] = ["x-garden-rules"]
        return document

    def test_validate_says_what_plan_says(self, work: Path, capsys) -> None:
        write(self._document(PREVIEW))
        code, issues = validated(capsys)
        assert code != 0
        found = [i for i in issues if i["code"] == "ERR_CONTRACT_REQUIRED_EXTENSION_UNKNOWN"]
        assert [(i["severity"], i["pointer"]) for i in found] == [
            ("error", "/requiredExtensions/0")
        ]
        assert "which this data-product-forge does not know." in found[0]["message"]

    def test_spec_only_goes_on(self, work: Path, capsys) -> None:
        write(self._document(PREVIEW))
        assert validated(capsys, "--spec-only")[0] == 0


class TestAScriptTheContractNeverNames:
    @pytest.mark.parametrize(
        "build",
        [
            {"pattern": "hybrid-reference", "engine": "python"},
            {"engine": "python"},
            {},
            {"engine": "airbyte"},
            {"engine": "glue"},
            {"pattern": "multi-stage", "engine": "python"},
            {"pattern": "acquisition", "engine": "python"},
        ],
    )
    def test_it_is_noted_and_not_run(self, work: Path, capsys, build: Dict[str, Any]) -> None:
        document = contract()
        document["builds"] = [{"id": "load", "outputs": ["sales"], **build}]
        assert _open_names.why_not_act(document) is None
        write(document)
        put("ingest.py", SCRIPT)
        _code, issues = validated(capsys)
        (note,) = [i for i in issues if i["code"] == "ERR_CONTRACT_BUILD_RUNS_NOTHING"]
        assert (note["severity"], note["pointer"]) == ("note", "/builds/0")
        assert "forge-cli runs nothing for it" in note["message"]
        assert main(APPLY) != 0
        assert not (work / "RAN").exists()

    def test_it_passes_strict_and_plan_and_ends_no_build_green(
        self, work: Path, capsys, caplog
    ) -> None:
        document = contract()
        document["builds"].append({"id": "register", "engine": "python", "outputs": []})
        write(document)
        put("ingest.py", SCRIPT)
        assert validated(capsys, "--strict")[0] == 0
        assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) == 0
        capsys.readouterr()
        # The other build lands its rows, and the run is still not green.
        assert main(APPLY) == 1
        assert (work / "out" / "sales.csv").exists()
        assert "Nothing was run for 1 build(s)" in said(capsys, caplog)
        assert main([*APPLY, "--allow-skipped-builds"]) == 0
        assert not (work / "RAN").exists()

    @pytest.mark.parametrize(
        "build",
        [
            {"engine": "glue", "execution": {"runtime": {"platform": "aws"}}},
            {"engine": "dataform", "execution": {"runtime": {"platform": "gcp"}}},
            {
                "pattern": "multi-stage",
                "properties": {
                    "stages": [
                        {
                            "name": "one",
                            "properties": {"sql": "SELECT 'a' AS sale_id"},
                            "outputs": ["sales"],
                        }
                    ]
                },
            },
        ],
    )
    def test_what_another_tool_or_the_planner_runs_is_not_refused_and_runs_no_script(
        self, work: Path, build: Dict[str, Any]
    ) -> None:
        import argparse
        import logging

        from fluid_build.build_runners.base import run_builds_from_args

        document = contract()
        document["builds"] = [{"id": "load", "outputs": ["sales"], **build}]
        assert _open_names.why_not_act(document) is None
        put("ingest.py", SCRIPT)
        args = argparse.Namespace(
            contract="contract.fluid.yaml",
            build_id=None,
            env=None,
            dry_run=False,
            delay=0,
            no_output=False,
            fail_fast=False,
            mode="amend-and-build",
            warehouse=None,
            allow_skipped_builds=True,
        )
        write(document)
        logger = logging.getLogger("test")
        assert run_builds_from_args(args, logger, force_run=True, contract=document) == 0
        assert not (work / "RAN").exists()

    def test_a_named_script_still_runs(self, work: Path) -> None:
        document = contract()
        document["builds"] = [
            {
                "id": "load",
                "engine": "python",
                "properties": {"model": "load"},
                "outputs": ["sales"],
            }
        ]
        write(document)
        put("load.py", SCRIPT)
        assert main(APPLY) == 0
        assert (work / "RAN").exists()


class TestAnSqlBuildWithoutSql:
    def _document(self, version: str, **build: Any) -> Dict[str, Any]:
        document = contract(version)
        document["builds"] = [{"id": "make", "engine": "sql", "outputs": ["sales"], **build}]
        return document

    @pytest.mark.parametrize("pattern", [{}, {"pattern": "embedded-logic"}])
    def test_of_0_8_it_is_valid_noted_and_not_built(
        self, work: Path, capsys, caplog, pattern: Dict[str, str]
    ) -> None:
        write(self._document(PREVIEW, **pattern))
        code, issues = validated(capsys, "--strict")
        assert code == 0, issues
        found = [i for i in issues if "names nothing to run" in i["message"]]
        assert [(i["severity"], i["pointer"]) for i in found] == [("note", "/builds/0")]
        assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) == 0
        assert "names nothing to run, so forge-cli runs nothing for it" in said(capsys, caplog)
        assert main(APPLY) == 1
        text = said(capsys, caplog)
        assert "names nothing to run: no properties.sql" in text and "Traceback" not in text

    @pytest.mark.parametrize(("version", "times"), [(PREVIEW, 1), ("0.7.6", 0)])
    def test_the_schedule_says_that_its_runs_run_nothing(
        self, work: Path, capsys, caplog, version: str, times: int
    ) -> None:
        trigger = {"trigger": {"type": "schedule", "cron": "0 6 * * *"}}
        write(self._document(version, pattern="embedded-logic", execution=trigger))
        command = ["generate", "schedule", "contract.fluid.yaml", "--scheduler", "airflow"]
        assert main([*command, "-o", "dags"]) == 0
        assert list(Path("dags").glob("*.py"))
        assert said(capsys, caplog).count("names nothing to run") == times

    @pytest.mark.parametrize("dry", [[], ["--dry-run"]])
    def test_of_0_7_apply_says_why_without_a_traceback(
        self, work: Path, capsys, caplog, dry: List[str]
    ) -> None:
        write(self._document("0.7.6", pattern="embedded-logic"))
        assert validated(capsys)[0] == 0
        assert main([*APPLY, *dry]) == 1
        text = said(capsys, caplog)
        assert "names nothing to run: no properties.sql" in text
        assert "Traceback" not in text


class TestWhereTheRejectedRecordsAre:
    GATE = {"rule": "not_null", "columns": ["name"], "severity": "error"}

    def test_an_overflow_names_the_folder_and_a_command_that_prints_it(
        self, work: Path, capsys, caplog
    ) -> None:
        write(acquisition(["people.csv"], gates=[self.GATE]))
        put("people.csv", "id,name\n1,Ada\n" + "".join(f"{n},\n" for n in range(2, 10_003)))
        assert main(APPLY) != 0
        record = next((work / ".fluid" / "runs").rglob("runs/*.json"))
        error = json.loads(record.read_text())["streams"][0]["error"]
        (folder,) = (work / ".fluid" / "dlq").iterdir()
        assert str(folder) in error
        assert "raise" not in error  # a DuckDB build has no field for the cap
        command = shlex.split(error.split("`")[1])
        run_id = command.index("--run-id")
        for typed in (command, command[:run_id] + command[run_id + 2 :]):
            capsys.readouterr()
            assert main([*typed[1:], "--limit", "1", "--json"]) == 0
            (line,) = json.loads(capsys.readouterr().out)
            assert json.loads(line["message"])["record"]["id"] == 10_002

    def test_the_newest_queue_of_the_product_and_of_no_other(self, tmp_path: Path) -> None:
        import os

        from fluid_build.build_runners._dlq import DLQConfig, DLQWriter
        from fluid_build.cli.ops.logs import LogComponent, fetch_logs

        for stamp, (run, product) in enumerate(
            [("run-a", "garden"), ("run-b", "garden"), ("run-c", "library")]
        ):
            with DLQWriter(DLQConfig(), run, tmp_path, product_id=product) as writer:
                writer.append("people", {"run": run}, "not_null")
            os.utime(writer.root, (1_000 + stamp, 1_000 + stamp))
        (line,) = fetch_logs(tmp_path, "garden", component=LogComponent.DLQ)
        assert json.loads(line.message)["record"] == {"run": "run-b"}
        assert fetch_logs(tmp_path, "shed", component=LogComponent.DLQ) == []

    def test_a_queue_somewhere_else_is_named_without_the_command(self, tmp_path: Path) -> None:
        from fluid_build.build_runners._dlq import DLQConfig, DLQOverflowError, DLQWriter

        config = DLQConfig(location=str(tmp_path / "queue"), max_records_before_abort=0)
        writer = DLQWriter(config, "run-a", tmp_path / ".fluid", product_id="garden")
        with pytest.raises(DLQOverflowError) as caught:
            writer.append("people", {}, "not_null")
        assert str(tmp_path / "queue" / "run-a") in caught.value.fix
        assert "fluid runs logs" not in caught.value.fix
        assert "delivery.dlq.maxRecordsBeforeAbort" in caught.value.fix

    def test_failed_streams_name_the_command_that_shows_why(
        self, work: Path, capsys, caplog
    ) -> None:
        write(acquisition(["people.csv", "missing.csv"]))
        put("people.csv", "id\n1\n")
        assert main(APPLY) != 0
        text = said(capsys, caplog)
        assert "fluid runs status garden.shop.sales --build load" in text
        state = str(work / ".fluid")
        command = ["runs", "status", "garden.shop.sales", "--build", "load", "--state-root", state]
        assert main([*command, "--json"]) == 0
        (run,) = json.loads(capsys.readouterr().out)["runs"]
        errors = {s["name"]: s["error"] for s in run["streams"]}
        assert "missing.csv" in errors["missing.csv"]


class TestStreamsThatArePaths:
    STREAMS = ["./data/people.csv", "./data/more/others.csv"]

    def test_they_are_written_read_back_and_written_again(self, work: Path) -> None:
        write(acquisition(self.STREAMS, path="out/data/people.csv.csv"))
        put("data/people.csv", "id\n1\n")
        put("data/more/others.csv", "id\n2\n")
        for _ in range(2):
            assert main(APPLY) == 0
        assert sorted(p.relative_to(work).as_posix() for p in (work / "out").rglob("*.csv")) == [
            "out/data/more/others.csv.csv",
            "out/data/people.csv.csv",
        ]
        assert main(["test", "contract.fluid.yaml"]) == 0
        assert main(["verify", "contract.fluid.yaml"]) == 0

    @pytest.mark.parametrize(
        ("streams", "why"),
        [
            (["../up.csv", "data/people.csv"], "may not hold '..'"),
            (["data/people.csv", "./data/people.csv"], "would write one file"),
        ],
    )
    def test_what_would_leave_the_folder_or_share_a_file_is_refused(
        self, work: Path, capsys, caplog, streams: List[str], why: str
    ) -> None:
        write(acquisition(streams))
        put("data/people.csv", "id\n1\n")
        put("../up.csv", "id\n3\n")
        before = sorted(p for p in work.parent.rglob("*.csv"))
        assert main(APPLY) != 0
        assert why in said(capsys, caplog)
        assert sorted(p for p in work.parent.rglob("*.csv")) == before

    def test_the_way_out_of_a_build_with_several_streams_is_a_build_of_its_own(
        self, work: Path, capsys, caplog
    ) -> None:
        """Every stream of a build reads ``source.connection.uri``: named there beside another
        stream, the file would land twice, once under the other stream's name."""
        put("data/people.csv", "id\n1\n")
        put("up.csv", "id\n3\n")
        document = acquisition(["data/../up.csv", "data/people.csv"])
        write(document)
        assert main(APPLY) != 0
        text = said(capsys, caplog)
        assert "give it a build of its own, which names it in source.connection.uri" in text
        assert "give the stream a plain name" not in text

        up = acquisition(["up"], path="out/up.csv")
        up["builds"][0]["properties"]["source"]["connection"] = {"uri": "data/../up.csv"}
        up["builds"][0]["id"], up["builds"][0]["outputs"] = "load_up", ["up"]
        up["exposes"][0]["exposeId"] = "up"
        document = acquisition(["data/people.csv"], path="out/sales.csv")
        document["builds"] += up["builds"]
        document["exposes"] += up["exposes"]
        write(document)
        assert main(APPLY) == 0, said(capsys, caplog)
        assert Path("out/sales.csv").read_text() == "id\n1\n"
        assert Path("out/up.csv").read_text() == "id\n3\n"


class TestAQualityExpressionWhereNothingRunsIt:
    RULE = [{"rule": "positive", "expression": "amount > 0", "severity": "error"}]

    def _document(self, version: str, platform: str) -> Dict[str, Any]:
        document = contract(version, schema=[{"name": "amount", "type": "integer"}])
        del document["builds"]
        document["exposes"][0]["contract"]["quality"] = self.RULE
        where = {"database": "garden", "table": "sales"}
        document["exposes"][0]["binding"] = (
            {"platform": "aws", "format": "parquet", "location": {**where, "region": "eu-west-1"}}
            if platform == "aws"
            else {
                "platform": "snowflake",
                "format": "snowflake_table",
                "location": {**where, "schema": "shop"},
            }
        )
        return document

    @pytest.mark.parametrize("platform", ["aws", "snowflake"])
    def test_of_0_8_is_a_note_and_fails_no_strict_run(
        self, work: Path, capsys, platform: str
    ) -> None:
        write(self._document(PREVIEW, platform))
        code, issues = validated(capsys, "--strict")
        assert code == 0, issues
        (note,) = [i for i in issues if i["code"] == "ERR_CONTRACT_QUALITY_EXPRESSION"]
        assert note["severity"] == "note" and "not checked" in note["message"]

    @pytest.mark.parametrize(("version", "checked_as"), [(PREVIEW, True), ("0.7.6", False)])
    def test_and_fluid_test_says_the_same_for_snowflake(
        self, work: Path, version: str, checked_as: bool
    ) -> None:
        from fluid_build.cli.contract_validation import ContractValidator

        write(self._document(version, "snowflake"))
        validator = ContractValidator(
            Path("contract.fluid.yaml"), use_cache=False, track_history=False, check_data=False
        )
        report = validator.validate()
        validator.check_data = True
        validator.provider_name = "snowflake"
        expose = validator.contract["exposes"][0]
        assert validator._expression_rules(expose, "sales", "exposes[0]") == []
        (check,) = [c for c in report.checks if c.name == "sales.positive"]
        assert check.not_checked is checked_as and not check.passed
        assert any("positive" in i.message for i in report.issues) is not checked_as


class TestAColumnOfTypeEnum:
    @pytest.mark.parametrize("command", [["test"], ["contract-validation"]])
    def test_is_a_type_of_the_specification(self, work: Path, command: List[str]) -> None:
        write(contract("0.7.6", schema=[{"name": "kind", "type": "enum('seed', 'tool')"}]))
        put("out/sales.csv", "kind\nseed\n")
        assert main([*command, "contract.fluid.yaml", "--strict"]) == 0


class TestACsvWithAHeaderAndNoRows:
    SCHEMA = [
        {"name": "sale_id", "type": "string"},
        {"name": "amount", "type": "integer", "required": True},
        {"name": "sold_on", "type": "date"},
    ]

    def _messages(self) -> List[str]:
        """What ``fluid test`` finds: its table wraps a message, so its report is read."""
        from fluid_build.cli.contract_validation import ContractValidator

        validator = ContractValidator(
            Path("contract.fluid.yaml"), use_cache=False, track_history=False
        )
        return [issue.message for issue in validator.validate().issues]

    @pytest.mark.parametrize("version", ["0.7.6", PREVIEW])
    def test_the_names_are_compared_and_no_types(self, work: Path, version: str) -> None:
        write(contract(version, schema=self.SCHEMA))
        put("out/sales.csv", "sale_id,amount,sold_on\n")
        assert not [m for m in self._messages() if "incorrect type" in m]
        assert main(["test", "contract.fluid.yaml"]) == 0

    def test_a_missing_name_still_fails(self, work: Path) -> None:
        write(contract(schema=self.SCHEMA))
        put("out/sales.csv", "sale_id,amont,sold_on\n")
        found = self._messages()
        assert "Field 'amount' is missing from actual schema" in found
        assert not [m for m in found if "incorrect type" in m]
        assert main(["test", "contract.fluid.yaml"]) != 0


def test_plan_does_not_call_a_contract_that_is_not_consistent_schema_invalid(
    work: Path, capsys, caplog
) -> None:
    document = contract()
    document["exposes"].append(json.loads(json.dumps(document["exposes"][0])))
    write(document)
    assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) != 0
    text = said(capsys, caplog)
    assert "a contract that ``fluid validate`` reports errors in" in text
    assert "schema-invalid" not in text


def test_plan_says_of_a_0_7_contract_what_it_said(work: Path, capsys, caplog) -> None:
    document = contract("0.7.6")
    del document["name"]
    write(document)
    assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) != 0
    assert "will not proceed on a schema-invalid contract." in said(capsys, caplog)
