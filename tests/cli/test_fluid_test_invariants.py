# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` judges ``contract.invariants[]``: on local DuckDB through one view per file
expose, on BigQuery and Databricks through the tables the bindings name (fake-backed), and as
not executed, rule by rule, wherever it cannot."""

from __future__ import annotations

import copy
import os
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import contract_validation  # noqa: E402
from fluid_build.cli.contract_validation import ContractValidator  # noqa: E402
from fluid_build.data_rules import _judge  # noqa: E402
from fluid_build.providers import quality_invariants as qi  # noqa: E402
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider  # noqa: E402
from fluid_build.providers.databricks_validation import DatabricksValidationProvider  # noqa: E402
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402
from fluid_build.providers.quality_expressions import (  # noqa: E402
    MAX_BYTES_BILLED,
    STATEMENT_TIMEOUT_SECONDS,
)


def garden(platform: str = "local", severity: str = "warning") -> Dict[str, Any]:
    def binding(table: str) -> Dict[str, Any]:
        if platform == "local":
            return {
                "platform": "local",
                "format": "parquet",
                "location": {"path": f"{table}.parquet"},
            }
        if platform == "gcp":
            return {
                "platform": "gcp",
                "format": "bigquery_table",
                "location": {
                    "properties": {
                        "project": "garden-demo-001",
                        "dataset": "plots_ds",
                        "table": table,
                    }
                },
            }
        return {
            "platform": platform,
            "location": {"database": "main", "schema": "plots_ds", "table": table},
        }

    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plots",
        "name": "Plots",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "beds",
                "kind": "table",
                "binding": binding("beds"),
                "contract": {
                    "schema": [
                        {"name": "bed_id", "type": "STRING"},
                        {"name": "height_cm", "type": "INTEGER"},
                    ]
                },
            },
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": binding("plots"),
                "contract": {
                    "schema": [
                        {"name": "plot_id", "type": "STRING"},
                        {"name": "bed_id", "type": "STRING"},
                    ],
                    "invariants": [
                        {"id": "bed_is_tall", "check": "bed.height_cm > 10", "severity": severity},
                        {"id": "plot_named", "check": "plot_id IS NOT NULL"},
                    ],
                },
                "semantics": {
                    "relationships": [
                        {
                            "name": "bed",
                            "to": "beds",
                            "fromColumns": ["bed_id"],
                            "toColumns": ["bed_id"],
                            "cardinality": "many_to_one",
                        }
                    ]
                },
            },
        ],
    }


def _write_files(directory: Path) -> None:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE beds AS SELECT * FROM (VALUES ('b1', 20), ('b2', 5)) t(bed_id, height_cm)"
    )
    con.execute(
        "CREATE TABLE plots AS SELECT * FROM "
        "(VALUES ('p1', 'b1'), ('p2', 'b2'), ('p3', 'b2')) t(plot_id, bed_id)"
    )
    for table in ("beds", "plots"):
        con.execute(f"COPY {table} TO '{directory / (table + '.parquet')}' (FORMAT PARQUET)")
    con.close()


def _validate(tmp_path: Path, contract: Dict[str, Any], **kwargs: Any):
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return ContractValidator(path, use_cache=False, track_history=False, **kwargs).validate()


def _invariants(report) -> Dict[str, Any]:
    return {c.rule_id: c for c in report.checks if c.rule_type == "invariant"}


# -- local DuckDB --------------------------------------------------------------------------


_NAMES = pytest.mark.skipif(os.name == "nt", reason="Windows allows no * or ? in a name")


@pytest.mark.parametrize("rows", ["in the declared file", "in the other one"])
@pytest.mark.parametrize(
    "name, other",
    [
        pytest.param("v[1]", "v1", id="set"),
        pytest.param("a*", "ab", id="star", marks=_NAMES),
        pytest.param("q?", "qq", id="one", marks=_NAMES),
    ],
)
def test_a_rule_reads_the_declared_file_and_not_one_its_name_matches(
    tmp_path: Path, name: str, other: str, rows: str
) -> None:
    """Both files are outputs of the contract, so both may be read."""
    contract = garden()
    beds, plots = contract["exposes"]
    beds["binding"].update(format="csv", location={"path": f"{other}.csv"})
    plots["binding"].update(format="csv", location={"path": f"{name}.csv"})
    plots["contract"]["invariants"] = [{"id": "plot_named", "check": "plot_id <> 'none'"}]
    del plots["semantics"]
    bad, good = "plot_id,bed_id\nnone,b1\n", "plot_id,bed_id\np1,b1\n"
    mine, its = (bad, good) if rows == "in the declared file" else (good, bad)
    (tmp_path / f"{name}.csv").write_text(mine, encoding="utf-8")
    (tmp_path / f"{other}.csv").write_text(its, encoding="utf-8")
    rule = _invariants(_validate(tmp_path, contract))["plot_named"]
    assert rule.passed is (mine == good)


@pytest.mark.skipif(os.name == "nt", reason="a link needs a right most accounts lack")
@pytest.mark.parametrize("name", ["v[1].csv", "V[1].csv"], ids=["same", "other letter case"])
def test_a_link_at_an_escaped_name_is_not_judged(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, name: str
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "plots.csv"
    outside.write_text("plot_id,bed_id\nnone,b1\n", encoding="utf-8")
    contract = garden()
    plots = contract["exposes"][1]
    plots["binding"].update(format="csv", location={"path": name})
    plots["contract"]["invariants"] = [{"id": "plot_named", "check": "plot_id <> 'none'"}]
    del plots["semantics"]
    (tmp_path / name.lower()).write_text("plot_id,bed_id\np1,b1\n", encoding="utf-8")
    (tmp_path / name.replace("[", "[[]")).symlink_to(outside)
    rule = _invariants(_validate(tmp_path, contract))["plot_named"]
    assert rule.passed or rule.actual == "not executed"


@_NAMES
def test_a_backslash_in_a_name_is_not_a_folder(tmp_path: Path) -> None:
    contract = garden()
    beds, plots = contract["exposes"]
    beds["binding"].update(format="csv", location={"path": "b/c[1].csv"})
    plots["binding"].update(format="csv", location={"path": "b\\c[1].csv"})
    plots["contract"]["invariants"] = [{"id": "plot_named", "check": "plot_id <> 'none'"}]
    del plots["semantics"]
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "c[1].csv").write_text("plot_id,bed_id\np1,b1\n", encoding="utf-8")
    (tmp_path / "b\\c[1].csv").write_text("plot_id,bed_id\nnone,b1\n", encoding="utf-8")
    assert not _invariants(_validate(tmp_path, contract))["plot_named"].passed


def test_an_invariant_over_two_exposes_is_judged_and_reported_by_id(tmp_path: Path) -> None:
    _write_files(tmp_path)
    report = _validate(tmp_path, garden())
    checks = _invariants(report)
    assert set(checks) == {"bed_is_tall", "plot_named"}
    tall = checks["bed_is_tall"]
    assert tall.passed is False and tall.severity == "warning"
    assert tall.actual == "2 violating of 3 covered"
    assert tall.expose_id == "plots"
    assert checks["plot_named"].passed is True
    assert report.is_valid() is True  # a warning does not fail the run


def test_an_error_severity_invariant_that_fails_fails_the_report(tmp_path: Path) -> None:
    _write_files(tmp_path)
    report = _validate(tmp_path, garden(severity="error"))
    assert _invariants(report)["bed_is_tall"].severity == "error"
    assert report.is_valid() is False


def test_checks_count_the_invariants_with_the_other_rules(tmp_path: Path) -> None:
    _write_files(tmp_path)
    report = _validate(tmp_path, garden())
    assert report.checks_passed == 1 and report.checks_failed == 1


def test_an_expose_that_is_not_a_readable_file_has_no_view_and_is_not_executed(
    tmp_path: Path,
) -> None:
    _write_files(tmp_path)
    (tmp_path / "beds.parquet").unlink()
    report = _validate(tmp_path, garden())
    tall = _invariants(report)["bed_is_tall"]
    assert tall.passed is False and tall.actual == "not executed"
    assert "no table of this run" in tall.message
    assert _invariants(report)["plot_named"].passed is True


@pytest.mark.parametrize("allowed", [False, True], ids=["elsewhere", "allowed"])
def test_an_expose_that_may_not_be_read_answers_like_one_that_is_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: bool
) -> None:
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(elsewhere) if allowed else "")
    contract = garden()
    contract["exposes"][0]["binding"]["location"]["path"] = str(elsewhere / "beds.parquet")
    _write_files(project)
    without = _invariants(_validate(project, contract))["bed_is_tall"]
    (project / "beds.parquet").rename(elsewhere / "beds.parquet")
    tall = _invariants(_validate(project, contract))["bed_is_tall"]
    assert without.actual == "not executed"
    if allowed:
        assert tall.actual != "not executed"
    else:
        assert (tall.actual, tall.message) == (without.actual, without.message)


def test_the_view_connection_reads_only_the_declared_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_files(tmp_path)
    outside = tmp_path / "outside.parquet"
    duckdb.connect().execute(f"COPY (SELECT 1 AS x) TO '{outside}' (FORMAT PARQUET)")
    seen: Dict[str, Any] = {}

    def spy(connection: Any, contract: Any, *, dialect: str, table_of: Any) -> List[Any]:
        for sql in (
            f"SELECT * FROM read_parquet('{outside}')",
            "SELECT * FROM read_text('/etc/hosts')",
        ):
            with pytest.raises(Exception):
                connection.execute(sql)
        seen["table_of"] = dict(table_of)
        return []

    monkeypatch.setattr(qi, "judge", spy)
    LocalValidationProvider({"base_dir": str(tmp_path)}).run_invariants(garden())
    assert seen["table_of"] == {"beds": '"beds"', "plots": '"plots"'}


def test_a_hostile_expose_id_is_quoted_as_one_identifier(tmp_path: Path) -> None:
    _write_files(tmp_path)
    contract = garden()
    hostile = 'beds" AS SELECT 1; DROP VIEW plots; --'
    contract["exposes"][0]["exposeId"] = hostile
    contract["exposes"][1]["semantics"]["relationships"][0]["to"] = hostile
    # the file is named by the binding, the view by the id
    results = LocalValidationProvider({"base_dir": str(tmp_path)}).run_invariants(contract)
    by_id = {r.rule_id: r for r in results}
    assert by_id["plot_named"].passed is True
    assert by_id["bed_is_tall"].passed is False and by_id["bed_is_tall"].actual != "not executed"


def test_contracts_without_invariants_list_nothing(tmp_path: Path) -> None:
    _write_files(tmp_path)
    contract = garden()
    del contract["exposes"][1]["contract"]["invariants"]
    assert _invariants(_validate(tmp_path, contract)) == {}


def test_no_data_judges_nothing(tmp_path: Path) -> None:
    _write_files(tmp_path)
    assert _invariants(_validate(tmp_path, garden(), check_data=False)) == {}


# -- the verdict, read back -----------------------------------------------------------------


def test_an_informational_rule_is_never_counted_as_passed() -> None:
    rules = qi.declared_rules(garden())
    key = _judge.rule_keys(rules)[0]
    results = qi.results_from_verdicts(
        rules,
        {key: {"covered": None, "violating": None, "holds": None, "skipped": "informational"}},
        "duckdb",
    )
    first = next(r for r in results if r.rule_id == key)
    assert first.passed is False and first.severity == "info" and first.actual == "informational"


@pytest.mark.parametrize(
    ("code", "fragment"),
    [
        ("duplicate-id", "share its id"),
        ("refused-by-validator", "validator refuses"),
        ("no-table", "no table of this run"),
        ("unsupported", "forge writes no exact SQL"),
    ],
)
def test_each_skip_code_reads_as_not_executed_with_its_reason(code: str, fragment: str) -> None:
    rules = qi.declared_rules(garden())
    keys = _judge.rule_keys(rules)
    verdicts = {
        k: {"covered": None, "violating": None, "holds": None, "skipped": code} for k in keys
    }
    results = qi.results_from_verdicts(rules, verdicts, "duckdb")
    assert results and all(r.passed is False and r.actual == "not executed" for r in results)
    assert fragment in results[0].message


# -- held, listed and unsupported platforms -------------------------------------------------


def test_snowflake_lists_every_invariant_not_executed_naming_the_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(contract_validation, "SNOWFLAKE_VALIDATION_AVAILABLE", False)
    contract = garden()
    for expose in contract["exposes"]:
        expose["binding"] = {"platform": "snowflake", "location": {"path": "x"}}
    checks = _invariants(_validate(tmp_path, contract))
    assert set(checks) == {"bed_is_tall", "plot_named"}
    assert all(c.passed is False and c.actual == "not executed" for c in checks.values())
    assert "on hold" in checks["bed_is_tall"].message
    assert checks["bed_is_tall"].severity == "warning"


class _AwsWithNoInvariantCheck:
    """An AWS validation provider with no way to judge invariants, for a run with no boto3."""

    def __init__(self, config: Any) -> None:
        self.config = config

    def validate_connection(self) -> bool:
        return True

    def run_invariants(self, contract: Any) -> None:
        return None


def test_a_provider_that_cannot_judge_lists_each_rule_by_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers import aws_validation

    monkeypatch.setattr(contract_validation, "AWS_VALIDATION_AVAILABLE", True)
    monkeypatch.setattr(aws_validation, "AWSValidationProvider", _AwsWithNoInvariantCheck)
    contract = garden()
    for expose in contract["exposes"]:
        expose["binding"] = {"platform": "aws", "format": "glue_table", "location": {"path": "x"}}
    checks = _invariants(_validate(tmp_path, contract))
    assert set(checks) == {"bed_is_tall", "plot_named"}
    assert all(c.passed is False and c.actual == "not executed" for c in checks.values())
    assert "does not judge them on aws" in checks["plot_named"].message


# -- BigQuery and Databricks, fake-backed ---------------------------------------------------


class _Row:
    def __init__(self, *values: Any) -> None:
        self._values = values

    def values(self) -> tuple:
        return self._values


class _Job:
    def __init__(self, rows: List[_Row]) -> None:
        self._rows = rows
        self.timeout: Any = None

    def result(self, timeout: Any = None) -> List[_Row]:
        self.timeout = timeout
        return self._rows


class _BigQueryClient:
    def __init__(self) -> None:
        self.queries: List[Dict[str, Any]] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        job = _Job([_Row(3, 2, 0)])
        self.queries.append({"sql": sql, "job_config": job_config, "job": job})
        return job


def test_bigquery_judges_through_the_bound_tables_with_the_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers import bigquery_validation as module

    stub = types.SimpleNamespace(QueryJobConfig=types.SimpleNamespace)
    monkeypatch.setattr(module, "bigquery", stub, raising=False)
    provider = BigQueryValidationProvider({"project_id": "garden-demo-001"})
    client = _BigQueryClient()
    provider._client = client
    results = provider.run_invariants(garden("gcp"))
    by_id = {r.rule_id: r for r in results}
    assert by_id["bed_is_tall"].passed is False
    assert by_id["bed_is_tall"].actual == "2 violating of 3 covered"
    sql = client.queries[0]["sql"]
    assert "`garden-demo-001`.`plots_ds`.`plots`" in sql
    for query in client.queries:
        assert query["job_config"].maximum_bytes_billed == MAX_BYTES_BILLED
        assert query["job_config"].job_timeout_ms == int(STATEMENT_TIMEOUT_SECONDS * 1000)
        assert query["job"].timeout == STATEMENT_TIMEOUT_SECONDS


def test_bigquery_gives_an_unsafe_table_reference_no_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers import bigquery_validation as module

    stub = types.SimpleNamespace(QueryJobConfig=types.SimpleNamespace)
    monkeypatch.setattr(module, "bigquery", stub, raising=False)
    contract = garden("gcp")
    contract["exposes"][0]["binding"]["location"]["properties"]["table"] = "beds`; DROP TABLE x; --"
    provider = BigQueryValidationProvider({"project_id": "garden-demo-001"})
    client = _BigQueryClient()
    provider._client = client
    by_id = {r.rule_id: r for r in provider.run_invariants(contract)}
    assert by_id["bed_is_tall"].actual == "not executed"
    assert "no table of this run" in by_id["bed_is_tall"].message
    assert all("DROP" not in q["sql"] for q in client.queries)


class _Api:
    def __init__(self) -> None:
        self.statements: List[str] = []

    def do(self, method: str, path: str, query: Any = None, body: Any = None, **kw: Any) -> Any:
        assert method == "POST" and path.rstrip("/") == "/api/2.0/sql/statements", (method, path)
        self.statements.append(body["statement"])
        columns = [{"name": n, "type_name": "LONG"} for n in ("c", "v", "h")]
        return {
            "statement_id": "s",
            "status": {"state": "SUCCEEDED"},
            "manifest": {"schema": {"columns": columns}},
            "result": {"data_array": [["3", "2", "0"]]},
        }


def _databricks(api: _Api) -> DatabricksValidationProvider:
    return DatabricksValidationProvider(
        {"client_factory": lambda: types.SimpleNamespace(api_client=api), "warehouse_id": "w"}
    )


def test_databricks_judges_through_the_bound_tables_with_a_statement_timeout() -> None:
    api = _Api()
    provider = _databricks(api)
    by_id = {r.rule_id: r for r in provider.run_invariants(garden("databricks"))}
    assert by_id["bed_is_tall"].actual == "2 violating of 3 covered"
    assert "`main`.`plots_ds`.`plots`" in api.statements[0]
    assert provider._expression_runner._sql._timeout == STATEMENT_TIMEOUT_SECONDS


def test_databricks_gives_an_unsafe_table_name_no_table() -> None:
    contract = copy.deepcopy(garden("databricks"))
    contract["exposes"][0]["binding"]["location"]["table"] = "bad-name`; drop"
    api = _Api()
    by_id = {r.rule_id: r for r in _databricks(api).run_invariants(contract)}
    assert by_id["bed_is_tall"].actual == "not executed"
    assert all("drop" not in s for s in api.statements)


def test_a_file_outside_the_declaration_roots_gets_no_view(tmp_path: Path) -> None:
    _write_files(tmp_path / "..")  # beside the contract's directory, outside it
    inner = tmp_path / "product"
    inner.mkdir()
    contract = garden()
    contract["exposes"][0]["binding"]["location"]["path"] = str(tmp_path.parent / "beds.parquet")
    results = LocalValidationProvider({"base_dir": str(inner)}).run_invariants(contract)
    by_id = {r.rule_id: r for r in results}
    assert by_id["bed_is_tall"].actual == "not executed"


def test_a_provider_that_answers_for_fewer_rules_does_not_hide_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_files(tmp_path)
    original = LocalValidationProvider.run_invariants

    def partial(self: Any, contract: Any) -> Any:
        return [r for r in original(self, contract) if r.rule_id == "plot_named"]

    monkeypatch.setattr(LocalValidationProvider, "run_invariants", partial)
    checks = _invariants(_validate(tmp_path, garden()))
    assert set(checks) == {"bed_is_tall", "plot_named"}
    assert checks["bed_is_tall"].passed is False and checks["bed_is_tall"].actual == "not executed"
