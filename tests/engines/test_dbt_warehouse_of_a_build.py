# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt build writes to the warehouse of its own exposes, not to that of the contract's first one.

A project for another warehouse builds the rows of a table with grants or policies where it has
none. Where forge would have to choose the warehouse, every command that leads to a dbt run says
the same, and names the line to write. A command that only reads the contract goes on."""

from __future__ import annotations

import copy
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
import yaml

from fluid_build._gcp_project import DBT_PROJECT_ENV, PROJECT_ENV
from fluid_build.build_runners import base
from fluid_build.build_runners.dbt import runner
from fluid_build.cli import main as cli_main
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import _gate_contract_for_apply
from fluid_build.cli.plan import _gate_contract_for_plan_or_apply
from fluid_build.engines.dbt import DbtEngine, _old_project
from fluid_build.engines.dbt import _types as dbt_types
from fluid_build.engines.dbt._old_project import ContractSource
from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.util.dbt_engine import adapter_for_build

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test_dbt_warehouse_of_a_build")
VERSIONS = [f"0.7.{patch}" for patch in range(1, 8)]
BINDINGS: Dict[str, Dict[str, Any]] = {
    "bigquery": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "library", "dataset": "open_shelf", "table": "visits"},
    },
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
    },
    "redshift": {
        "platform": "aws",
        "format": "redshift_table",
        "location": {"database": "shelf", "schema": "lending", "table": "returns"},
    },
    "databricks": {
        "platform": "databricks",
        "format": "delta_table",
        "location": {"database": "shelf", "schema": "lending", "table": "fines"},
    },
    "files": {
        "platform": "aws",
        "format": "parquet",
        "location": {"bucket": "open-shelf", "path": "exports/", "region": "eu-north-1"},
    },
    "topic": {"platform": "kafka", "format": "kafka_topic", "location": {"topic": "loans"}},
    "glue": {
        "platform": "aws",
        "format": "iceberg",
        "location": {"database": "shelf", "table": "loans", "region": "eu-north-1"},
    },
}


def _expose(where: str) -> Dict[str, Any]:
    return {
        "exposeId": f"on_{where}",
        "kind": "table",
        "binding": copy.deepcopy(BINDINGS[where]),
        "contract": {"schema": [{"name": "loan_id", "type": "string", "required": True}]},
    }


def _build(
    outputs: Optional[List[str]] = None, platform: Optional[str] = None, engine: str = "dbt"
) -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "id": "_".join(outputs or ["all"]),
        "engine": engine,
        "pattern": "hybrid-reference",
        "repository": "./dbt_project",
        "properties": {"model": "loans"},
    }
    if outputs is not None:
        build["outputs"] = outputs
    if platform:
        build["execution"] = {"runtime": {"platform": platform}}
    return build


def _contract(
    exposes: List[str], *builds: Dict[str, Any], version: str = "0.7.7"
) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "shelf.loans",
        "name": "Shelf loans",
        "domain": "lending",
        "metadata": {"layer": "Gold", "owner": {"team": "shelf", "email": "shelf@example.org"}},
        "exposes": [_expose(where) for where in exposes],
        "builds": list(builds),
    }


def _refusal(contract: Dict[str, Any], index: int = 0) -> Optional[str]:
    return dbt_types.warehouse_refusal(contract["builds"][index], contract)


# ── Which warehouse ──────────────────────────────────────────────────────


@pytest.mark.parametrize("own", ["bigquery", "snowflake", "redshift", "databricks"])
@pytest.mark.parametrize("other", ["bigquery", "snowflake", "redshift", "databricks", "topic"])
@pytest.mark.parametrize("own_first", [True, False])
def test_the_exposes_a_build_writes_say_its_warehouse(
    own: str, other: str, own_first: bool
) -> None:
    if own == other:
        pytest.skip("one warehouse")
    order = [own, other] if own_first else [other, own]
    contract = _contract(order, _build([f"on_{own}"]))

    assert adapter_for_build(contract["builds"][0], contract) == own
    # A topic is on no warehouse, so no rows change theirs.
    assert (_refusal(contract) is None) is (own_first or other == "topic")


@pytest.mark.parametrize("beside", ["files", "topic"])
def test_files_and_topics_are_no_second_warehouse(beside: str) -> None:
    contract = _contract(["snowflake", beside], _build())

    assert adapter_for_build(contract["builds"][0], contract) == "snowflake"
    assert _refusal(contract) is None


def _bound(platform: str, fmt: str, **location: str) -> Dict[str, Any]:
    return {"platform": platform, "format": fmt, "location": location}


RAW_S3 = _bound("aws", "parquet", bucket="open-shelf", path="raw/")
RAW_GLUE = _bound("aws", "parquet", database="lake", table="raw", bucket="open-shelf", path="raw/")
RAW_REDSHIFT = _bound("aws", "redshift_table", database="shelf", schema="lending", table="raw")
RAW_SNOWFLAKE = _bound("snowflake", "snowflake_table", database="D", schema="S", table="RAW")
RAW_BIGQUERY = _bound("gcp", "bigquery_table", project="library", dataset="raw", table="raw")
GLUE_ICEBERG = _bound("aws", "iceberg", database="lake", table="loans")
GLUE_ICEBERG_WITH_A_BUCKET = {
    **GLUE_ICEBERG,
    "location": {**GLUE_ICEBERG["location"], "bucket": "open-shelf", "path": "loans/"},
}
RAW_DATABRICKS = _bound("databricks", "delta_table", database="main", schema="shelf", table="raw")
GLUE_PARQUET = {**RAW_GLUE, "location": {**RAW_GLUE["location"], "table": "loans"}}
ATHENA = _bound("aws", "athena_table", database="lake", table="loans")
POSTGRES = _bound("postgres", "postgres_table", database="shelf", schema="lending", table="loans")
REDSHIFT = _bound("aws", "redshift_table", database="shelf", schema="lending", table="loans")
SNOWFLAKE = _bound("snowflake", "snowflake_table", database="D", schema="S", table="LOANS")
BIGQUERY = _bound("gcp", "bigquery_table", project="library", dataset="shelf", table="loans")


@pytest.mark.parametrize(
    "first, own, said",
    [
        # A lake on one cloud: no warehouse is in the contract, so no rows land in one.
        (RAW_S3, GLUE_ICEBERG, "goes on"),
        (RAW_GLUE, GLUE_PARQUET, "goes on"),
        (RAW_S3, ATHENA, "goes on"),
        (RAW_REDSHIFT, REDSHIFT, "goes on"),
        (RAW_REDSHIFT, GLUE_ICEBERG, "stops"),
        (RAW_REDSHIFT, ATHENA, "stops"),
        (RAW_SNOWFLAKE, ATHENA, "stops"),
        (RAW_SNOWFLAKE, POSTGRES, "stops"),
        (RAW_BIGQUERY, ATHENA, "stops"),
        (RAW_SNOWFLAKE, RAW_S3, "stops"),
        (RAW_SNOWFLAKE, _bound("local", "csv", path="loans.csv"), "goes on"),
        # Not to be "repaired": the model forge writes names a catalog linked to Glue, so dbt on
        # Snowflake writes the declared table itself. BigQuery and Databricks do not reach it.
        (RAW_SNOWFLAKE, GLUE_ICEBERG, "goes on"),
        (RAW_BIGQUERY, GLUE_ICEBERG_WITH_A_BUCKET, "stops"),
        (RAW_DATABRICKS, GLUE_ICEBERG, "stops"),
        (_bound("gcp", "parquet", bucket="open-shelf", path="raw/"), BIGQUERY, "goes on"),
        (_bound("local", "csv", path="raw.csv"), SNOWFLAKE, "goes on"),
        (_bound("kafka", "kafka_topic", topic="raw"), SNOWFLAKE, "goes on"),
        (RAW_S3, SNOWFLAKE, "goes on"),
        (RAW_BIGQUERY, SNOWFLAKE, "stops"),
    ],
)
def test_ordinary_contracts(first: Dict[str, Any], own: Dict[str, Any], said: str) -> None:
    contract = _contract(["files", "files"], _build(["loans"]))
    raw, loans = contract["exposes"]
    raw.update(exposeId="raw", binding=copy.deepcopy(first))
    loans.update(exposeId="loans", binding=copy.deepcopy(own))
    refusal = _refusal(contract)

    assert ("stops" if refusal else "goes on") == said, refusal


def test_a_build_that_writes_on_this_machine_is_built_on_duckdb() -> None:
    contract = _contract(["snowflake", "files"], _build(["on_files"]))
    contract["exposes"][1]["binding"] = _bound("local", "csv", path="loans.csv")

    assert adapter_for_build(contract["builds"][0], contract) == "duckdb"


@pytest.mark.parametrize("whose", ["the first expose's", "its own"])
def test_a_volume_no_catalog_can_name_does_not_hide_the_refusal(whose: str) -> None:
    contract = _contract(["snowflake", "glue"], _build(["on_glue"]))
    first, own = (expose["binding"] for expose in contract["exposes"])
    named = first if whose == "the first expose's" else own
    named.update(format="iceberg", icebergConfig={"properties": {"external_volume": "my-vol"}})
    if named is first:
        own["format"] = "athena_table"
    else:
        own["location"]["catalog"] = "snowflake-managed"

    assert "its rows would land there" in (_refusal(contract) or "")


def test_a_table_of_no_warehouse_is_told_its_three_ways_on() -> None:
    contract = _contract(["snowflake", "glue"], _build(["on_glue"]))
    contract["exposes"][1]["binding"]["format"] = "athena_table"
    said = _refusal(contract) or ""
    assert "its rows would land there" in said and "dbt-athena" in said
    assert "to local to run dbt on DuckDB, or to snowflake" in said

    build = contract["builds"][0]
    for way in (
        {"engine": "dbt-athena"},
        *({"execution": {"runtime": {"platform": p}}} for p in ("local", "snowflake")),
    ):
        contract["builds"] = [{**build, **way}]
        assert FluidSchemaManager().validate_contract(contract, offline_only=True).is_valid
        assert _refusal(contract) is None


def test_an_iceberg_table_in_a_dataset_is_in_bigquery() -> None:
    contract = _contract(["snowflake", "bigquery"], _build(["on_bigquery"]))
    contract["exposes"][1]["binding"]["format"] = "iceberg"

    assert adapter_for_build(contract["builds"][0], contract) == "bigquery"


@pytest.mark.parametrize(
    "build",
    [
        _build(platform="snowflake"),
        _build(platform="local"),
        _build(engine="dbt-snowflake"),
        _build(engine="dbt-postgres"),
        _build(engine="sql"),
    ],
    ids=["platform", "this machine", "adapter", "another adapter", "not dbt"],
)
def test_what_is_written_down_is_not_judged(build: Dict[str, Any]) -> None:
    assert _refusal(_contract(["bigquery", "snowflake"], build)) is None


@pytest.mark.parametrize("outputs", [None, [], ["a_stage"], ["on_bigquery", "on_snowflake"]])
@pytest.mark.parametrize("order", [["bigquery", "snowflake"], ["snowflake", "bigquery"]])
def test_a_build_of_two_warehouses_is_refused_with_both_ways_on(
    order: List[str], outputs: Optional[List[str]]
) -> None:
    said = _refusal(_contract(order, _build(outputs)))

    assert said is not None
    assert (
        "exposes[on_bigquery] on bigquery" in said and "exposes[on_snowflake] on snowflake" in said
    )
    assert "a repository of its own" in said and "builds[0].execution.runtime.platform" in said
    assert "do not reach their own tables" in said


# ── The line that the message names ──────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("own", ["bigquery", "snowflake", "redshift", "databricks"])
def test_the_line_to_write_is_valid_in_every_schema_and_leads_there(own: str, version: str) -> None:
    if own == "redshift" and version in ("0.7.1", "0.7.2"):
        pytest.skip("these versions have no format for a Redshift table")
    first = "bigquery" if own == "snowflake" else "snowflake"
    contract = _contract([first, own], _build([f"on_{own}"]), version=version)
    said = _refusal(contract)
    line = re.search(r"Set builds\[0\]\.execution\.runtime\.platform to (\w+) to", said or "")
    assert line, said

    contract["builds"][0]["execution"] = {"runtime": {"platform": line.group(1)}}
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    assert result.is_valid, result.errors
    assert _refusal(contract) is None
    assert adapter_for_build(contract["builds"][0], contract) == own


# ── The same answer in every command ─────────────────────────────────────


@pytest.fixture
def product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Dict[str, Any]], Path]:
    monkeypatch.chdir(tmp_path)

    def write(contract: Dict[str, Any]) -> Path:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        return path

    return write


COMMANDS = [
    ["validate", "contract.fluid.yaml", "--offline"],
    ["plan", "contract.fluid.yaml", "--out", "plan.json"],
    ["generate", "transformation", "contract.fluid.yaml", "-o", "dbt_project"],
    ["apply", "contract.fluid.yaml", "--yes", "--dry-run"],
]


@pytest.mark.parametrize("command", COMMANDS, ids=[c[0] for c in COMMANDS])
@pytest.mark.parametrize(
    "exposes, outputs",
    [(["bigquery", "snowflake"], ["on_snowflake"]), (["snowflake", "bigquery"], None)],
    ids=["another first", "two"],
)
def test_every_command_that_leads_to_dbt_stops(
    product: Any,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    command: List[str],
    exposes: List[str],
    outputs: Optional[List[str]],
) -> None:
    product(_contract(exposes, _build(outputs)))

    assert cli_main(command) != 0
    shown = capsys.readouterr()
    said = re.sub(r"\s+", "", shown.out + shown.err + caplog.text)
    assert "builds[0].execution.runtime.platform" in said
    assert not Path("dbt_project/profiles.yml").exists()


#: Builds that dbt does not run: a script, and inline SQL, which runs as such with ``engine: dbt`` too.
NOT_DBT = {
    "no engine": {"pattern": "hybrid-reference", "repository": "./load"},
    "sql": {"pattern": "embedded-logic", "properties": {"sql": "select 1 as loan_id"}},
    "sql of dbt": {
        "pattern": "embedded-logic",
        "engine": "dbt",
        "properties": {"sql": "select 1 as loan_id"},
    },
}


#: Applies the one build, and nothing through OpenTofu.
_THE_BUILD = ["--mode", "amend-and-build", "--build-id", "export", "--yes", "--dry-run"]


@pytest.mark.parametrize("command", ["validate", "plan", "apply"])
@pytest.mark.parametrize("kind", NOT_DBT)
@pytest.mark.parametrize("own", ["files", "bigquery", "snowflake"])
@pytest.mark.parametrize("first", ["bigquery", "snowflake", "databricks", "redshift"])
def test_a_build_that_dbt_does_not_run_goes_on(
    product: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    first: str,
    own: str,
    kind: str,
    command: str,
) -> None:
    if own == first:
        pytest.skip("one warehouse")
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")
    given: List[str] = []
    monkeypatch.setattr(
        base, "_execute_embedded_sql_build", lambda *args, **more: given.append("sql") or 0
    )
    monkeypatch.setattr(runner, "execute_dbt_build", lambda *args, **more: given.append("dbt") or 0)
    cloud = {"bigquery": "gcp", "redshift": "aws"}.get(first, first)
    more = {"validate": ["--offline"], "plan": ["--provider", cloud], "apply": _THE_BUILD}
    path = product(
        _contract(
            # A second cloud keeps a build mode away from OpenTofu.
            [first, own, *(["snowflake"] if (first, own) == ("redshift", "files") else [])],
            _build([f"on_{first}"], engine="python"),
            {"id": "export", "outputs": [f"on_{own}"], **copy.deepcopy(NOT_DBT[kind])},
        )
    )
    for folder in ("load", "dbt_project"):
        (path.parent / folder).mkdir()
        (path.parent / folder / "ingest.py").write_text("print(1)\n", encoding="utf-8")

    code = cli_main([command, "contract.fluid.yaml", *more[command]])
    shown = capsys.readouterr()
    assert code == 0, shown.out + shown.err + caplog.text
    if command == "apply":
        assert given == ([] if kind == "no engine" else ["sql"])


def test_generate_transformation_still_asks_where_it_would_write_a_dbt_project(
    product: Any,
) -> None:
    build = {"id": "export", "outputs": ["on_bigquery"], **copy.deepcopy(NOT_DBT["sql of dbt"])}
    product(_contract(["snowflake", "bigquery"], build))
    assert cli_main(COMMANDS[2]) != 0
    assert not Path("dbt_project/profiles.yml").exists()


def test_a_command_that_only_reads_the_contract_goes_on() -> None:
    contract = _contract(["bigquery", "snowflake"], _build(["on_snowflake"]))
    for command in ("plan", "generate iac", "genie"):
        _gate_contract_for_plan_or_apply(contract, LOG, command=command)


def test_with_the_line_written_the_project_is_for_that_warehouse(product: Any) -> None:
    product(_contract(["bigquery", "snowflake"], _build(["on_snowflake"], "snowflake")))

    assert cli_main(COMMANDS[0]) == 0
    assert cli_main(COMMANDS[2]) == 0
    (profile,) = yaml.safe_load(Path("dbt_project/profiles.yml").read_text("utf-8")).values()
    assert {output["type"] for output in profile["outputs"].values()} == {"snowflake"}


def test_a_databricks_build_is_told_once(product: Any, capsys: pytest.CaptureFixture[str]) -> None:
    product(_contract(["snowflake", "databricks"], _build(["on_databricks"])))

    assert cli_main(COMMANDS[0]) != 0
    shown = capsys.readouterr()
    said = re.sub(r"\s+", "", shown.out + shown.err)
    assert said.count("builds[0].execution.runtime.platform") == 1


# ── The schema of the profile ────────────────────────────────────────────


@pytest.mark.parametrize("own, key", [("snowflake", "schema"), ("bigquery", "dataset")])
def test_the_profile_takes_no_schema_from_another_warehouse(own: str, key: str) -> None:
    other = "bigquery" if own == "snowflake" else "snowflake"
    platform = {"snowflake": "snowflake", "bigquery": "gcp"}[own]
    contract = _contract([other, own], _build([f"on_{own}"], platform))
    files = DbtEngine().generate(contract, contract["builds"][0])
    (profile,) = yaml.safe_load(files["profiles.yml"]).values()

    assert profile["outputs"]["dev"][key] == BINDINGS[own]["location"][key]


# ── A project that is already there ──────────────────────────────────────


def _project_for(first: str, folder: Path) -> Path:
    """The project that an earlier forge wrote for ``first``, the contract's first expose."""
    platform = {"snowflake": "snowflake", "bigquery": "gcp"}[first]
    contract = _contract(["bigquery", "snowflake"], _build(None, platform))
    for path, text in DbtEngine().generate(contract, contract["builds"][0]).items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")
    return folder


@pytest.fixture
def run(product: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """Runs the build of ``own`` in the project; returns the exit code and whether dbt started."""
    started: List[Any] = []

    def no_dbt(*args: Any, **kwargs: Any) -> List[str]:
        started.append(args)
        raise RuntimeError("dbt would start now")

    for name in ("DBT_PROFILES_DIR", "DBT_TARGET", "DBT_EXECUTABLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner, "build_dbt_command", no_dbt)
    monkeypatch.setattr(runner, "_list_models", lambda *args, **kwargs: [])

    def go(own: str, project: Path, **options: Any) -> Any:
        contract = options.pop("contract", None)
        if contract is None:
            platform = {"snowflake": "snowflake", "bigquery": "gcp"}[own]
            contract = _contract(["bigquery", "snowflake"], _build([f"on_{own}"], platform))
        path = product(contract)
        options = {"contract": contract, **options}
        code = runner.execute_dbt_build(contract["builds"][0], project, path.parent, **options)
        return code, bool(started)

    return go


@pytest.mark.parametrize("own, first", [("snowflake", "bigquery"), ("bigquery", "snowflake")])
@pytest.mark.parametrize("dry_run", [True, False])
def test_an_old_project_for_another_warehouse_stops_before_dbt(
    tmp_path: Path,
    run: Any,
    capsys: pytest.CaptureFixture[str],
    own: str,
    first: str,
    dry_run: bool,
) -> None:
    code, started = run(own, _project_for(first, tmp_path / "dbt_project"), dry_run=dry_run)

    shown = capsys.readouterr()
    said = " ".join((shown.out + shown.err).split())
    assert code == 1 and not started
    assert f"writes to {own}" in said and f"targets {first}" in said
    assert "fluid generate transformation --build-index 0" in said


def test_a_platform_that_is_not_the_table_s_does_not_hide_an_old_project(
    tmp_path: Path, run: Any
) -> None:
    """``aws`` stands for Redshift; the table is in Snowflake, and the old project in BigQuery."""
    contract = _contract(["bigquery", "snowflake"], _build(["on_snowflake"], "aws"))
    project = _project_for("bigquery", tmp_path / "dbt_project")

    assert run("snowflake", project, contract=contract) == (1, False)


def test_a_profile_somebody_has_put_right_goes_on(tmp_path: Path, run: Any) -> None:
    project = _project_for("bigquery", tmp_path / "dbt_project")
    profile = project / "profiles.yml"
    text = profile.read_text("utf-8").replace("type: bigquery", "type: snowflake")
    profile.write_text(text, encoding="utf-8")

    assert run("snowflake", project)[1]


def test_a_duckdb_project_that_forge_wrote_for_a_topic_stops(
    tmp_path: Path, run: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project_for("bigquery", tmp_path / "dbt_project")
    profile = project / "profiles.yml"
    text = profile.read_text("utf-8").replace("type: bigquery", "type: duckdb")
    profile.write_text(text, encoding="utf-8")

    code, started = run("snowflake", project)
    shown = capsys.readouterr()
    said = " ".join((shown.out + shown.err).split())
    assert code == 1 and not started
    assert "targets duckdb" in said and "execution.runtime.platform to local, in an overlay" in said


def test_the_way_out_of_a_named_adapter_is_its_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """``engine: dbt-snowflake`` stays on Snowflake whatever the platform says."""
    project = _project_for("bigquery", tmp_path / "dbt_project")
    profile = project / "profiles.yml"
    text = profile.read_text("utf-8").replace("type: bigquery", "type: duckdb")
    profile.write_text(text, encoding="utf-8")

    def outcome(engine: str, platform: Optional[str] = None) -> Any:
        build = _build(["on_snowflake"], platform, engine=engine)
        return run("snowflake", project, contract=_contract(["snowflake"], build))

    assert outcome("dbt-snowflake") == (1, False)
    shown = capsys.readouterr()
    said = " ".join((shown.out + shown.err).split())
    assert "set builds[0].engine to dbt-duckdb, in an overlay if only this machine uses it" in said
    assert "DBT_PROFILES_DIR" in said and "runtime.platform" not in said
    assert outcome("dbt-snowflake", "local") == (1, False), "so that is no way out"
    assert outcome("dbt-duckdb")[1]


def test_a_named_adapter_goes_on_with_a_profile_of_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any
) -> None:
    project = _project_for("snowflake", tmp_path / "dbt_project")
    text = (project / "profiles.yml").read_text("utf-8")
    (project / "profiles.yml").write_text(text.replace("type: snowflake", "type: duckdb"), "utf-8")
    contract = _contract(["snowflake"], _build(["on_snowflake"], engine="dbt-snowflake"))
    assert run("snowflake", project, contract=contract) == (1, False)
    monkeypatch.setenv("DBT_PROFILES_DIR", str(project))
    assert run("snowflake", project, contract=contract)[1]


@pytest.mark.parametrize("platform", [None, "aws"])
def test_a_build_of_files_may_run_on_duckdb(tmp_path: Path, run: Any, platform: Any) -> None:
    project = _project_for("bigquery", tmp_path / "dbt_project")
    profile = project / "profiles.yml"
    text = profile.read_text("utf-8").replace("type: bigquery", "type: duckdb")
    profile.write_text(text, encoding="utf-8")

    contract = _contract(["files"], _build(["on_files"], platform))
    assert run("files", project, contract=contract)[1]


@pytest.mark.parametrize("whose", ["the author's", "the operator's", "another adapter's"])
def test_a_profile_that_is_not_forge_s_choice_is_not_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any, whose: str
) -> None:
    project = _project_for("bigquery", tmp_path / "dbt_project")
    profile = project / "profiles.yml"
    text = profile.read_text("utf-8")
    header = text[: text.index("loans:")]
    # Somebody's own profile names its place, and does not ask forge for it.
    document = yaml.safe_load(text)
    for output in document["loans"]["outputs"].values():
        output.update(project="library", location="EU")
    own = yaml.safe_dump(document)
    if whose == "the author's":
        profile.write_text(own, encoding="utf-8")
    elif whose == "the operator's":
        profile.write_text(header + own, encoding="utf-8")
        monkeypatch.setenv("DBT_PROFILES_DIR", str(project))
    else:
        profile.write_text(text.replace("type: bigquery", "type: postgres"), encoding="utf-8")

    assert run("snowflake", project)[1]


def test_the_operator_s_profile_does_not_fall_back_to_the_project_it_was_written_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """It asks forge for the project of the run, and a build for Snowflake names none."""
    project = _project_for("bigquery", tmp_path / "dbt_project")
    assert DBT_PROJECT_ENV in (project / "profiles.yml").read_text("utf-8")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(project))
    for name in (DBT_PROJECT_ENV, *PROJECT_ENV, "GCP_PROJECT"):
        monkeypatch.delenv(name, raising=False)

    assert run("snowflake", project) == (1, False)
    shown = capsys.readouterr()
    assert "nothing names the BigQuery project" in " ".join((shown.out + shown.err).split())


# ── The contract that is applied, not the file beside the project ────────


@pytest.fixture
def dbt_starts(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """The runs that got as far as starting dbt. None does."""
    started: List[Any] = []

    def no_dbt(*args: Any, **kwargs: Any) -> List[str]:
        started.append(args)
        raise RuntimeError("dbt would start now")

    for name in ("DBT_PROFILES_DIR", "DBT_TARGET", "DBT_EXECUTABLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner, "build_dbt_command", no_dbt)
    return started


def _with_an_overlay(product: Any, base: str, prod: str, name: str = "contract.fluid.yaml") -> Path:
    """The expose ``loans``, bound to ``base`` and in the overlay of ``prod`` to ``prod``. A second
    platform keeps ``apply`` away from OpenTofu, which would run before the build."""
    contract = _contract(
        [base, "files"], _build(["loans"]), _build(["on_files"], "local", engine="python")
    )
    contract["exposes"][0]["exposeId"] = "loans"
    path = product(contract)
    exposes = copy.deepcopy(contract["exposes"])
    exposes[0]["binding"] = BINDINGS[prod]
    overlay = {"exposes": exposes}
    (path.parent / "overlays").mkdir()
    (path.parent / "overlays/prod.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
    return path.rename(path.with_name(name))


def _apply(path: Path, *more: str) -> int:
    mode = ["--mode", "amend-and-build", "--build-id", "loans", "--yes", "--allow-data-loss"]
    return cli_main(["apply", path.name, *mode, *more])


@pytest.mark.parametrize("name", ["contract.fluid.yaml", "product.yaml"])
@pytest.mark.parametrize("base, prod", [("snowflake", "bigquery"), ("bigquery", "snowflake")])
def test_the_run_is_judged_by_the_contract_of_its_environment(
    product: Any,
    dbt_starts: List[Any],
    capsys: pytest.CaptureFixture[str],
    base: str,
    prod: str,
    name: str,
) -> None:
    path = _with_an_overlay(product, base, prod, name)
    generate = ["generate", "transformation", path.name, "-o", "dbt_project", "--overwrite"]

    assert cli_main(generate) == 0  # without --env: the project of the other environment
    _apply(path, "--env", "prod")
    shown = capsys.readouterr()
    said = " ".join((shown.out + shown.err).split())
    assert not dbt_starts
    assert f"writes to {prod}" in said and f"targets {base}" in said
    # The command it names is the one that puts it right.
    assert f"fluid generate transformation {name} --env prod --build-index 0" in said

    assert cli_main([*generate, "--env", "prod"]) == 0
    _apply(path, "--env", "prod")
    assert dbt_starts


def test_a_copy_of_a_build_without_an_id_keeps_its_number() -> None:
    contract = _contract(
        ["bigquery", "snowflake"], _build(["on_bigquery"]), _build(["on_snowflake"])
    )
    for build in contract["builds"]:
        del build["id"]
    second = copy.deepcopy(contract["builds"][1])

    assert "builds[1].execution" in (dbt_types.warehouse_refusal(second, contract) or "")


def test_a_wrong_schema_on_databricks_names_the_build_in_its_file() -> None:
    wanted = _old_project._Wanted(
        "loans", ("main", "shelf", "loans"), "b", 0, warehouse="Databricks", guard="a row filter"
    )
    source = ContractSource("loans.yaml", "prod", {"a": 0, "b": 1})
    said = _old_project._refusal(Path("dbt"), wanted, "dbt builds it elsewhere", True, source)

    assert (
        "Make that main.shelf for build 'b' (builds[1] of loans.yaml with --env prod): as" in said
    )


def test_the_message_counts_the_builds_as_the_file_does(
    tmp_path: Path, run: Any, capsys: Any
) -> None:
    """A managed job's build is taken out of the contract before the others run."""
    project = _project_for("bigquery", tmp_path / "dbt_project")
    whole = _contract(
        ["bigquery", "snowflake"],
        {"id": "ingest", "engine": "flink", "pattern": "acquisition", "outputs": ["on_bigquery"]},
        _build(["on_snowflake"], "snowflake"),
    )
    path = tmp_path / "loans of today.yaml"
    path.write_text(yaml.safe_dump(whole), encoding="utf-8")
    applied = {**whole, "builds": whole["builds"][1:], "exposes": whole["exposes"][1:]}

    code, started = run(
        "snowflake", project, contract=applied, source=ContractSource.of(path, None)
    )
    shown = capsys.readouterr()
    said = " ".join((shown.out + shown.err).split())
    assert code == 1 and not started
    assert "transformation 'loans of today.yaml' --build-index 1" in said
    assert "builds[1].execution.runtime.platform" in said


# ── Modes that start no build ────────────────────────────────────────────


def test_a_scheduled_maintenance_goes_on() -> None:
    contract = _contract(["bigquery", "snowflake"], _build(["on_snowflake"]))
    _gate_contract_for_apply(contract, LOG, local_iceberg=False, sql=False, dbt=False)
    with pytest.raises(CLIError) as raised:
        _gate_contract_for_apply(contract, LOG)
    assert raised.value.event == "dbt_warehouse_refused"


@pytest.mark.parametrize("mode", ["reconcile", "maintain"])
def test_a_mode_without_builds_does_not_ask_for_a_warehouse(
    product: Any, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    product(_contract(["bigquery", "snowflake"], _build(["on_snowflake"])))
    cli_main(["apply", "contract.fluid.yaml", "--mode", mode, "--yes"])
    shown = capsys.readouterr()
    assert "warehouse_refused" not in (shown.out + shown.err + caplog.text).lower()


def test_a_contract_without_dbt_does_not_load_the_dbt_engine() -> None:
    """``fluid plan`` asks for a dbt build's warehouse; the engine is about twenty modules."""
    script = (
        "import sys\n"
        "from fluid_build.cli.plan import refuse_unchosen_dbt_warehouse as refuse\n"
        "refuse({'builds': [{'id': 'load', 'engine': 'python'}], 'exposes': []})\n"
        "print('loaded', *(name for name in sys.modules if name.startswith('fluid_build.engines')))\n"
    )
    ran = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
    )
    assert ran.stdout.split() == ["loaded"], ran.stderr
