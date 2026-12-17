# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A local Iceberg expose that a build runner lands is published like one a SQL build writes.

A DuckDB acquisition build, a dbt build and a script build land a Parquet file and nothing
else. ``fluid apply --mode amend-and-build`` then publishes the file into the table through
the writer a SQL build uses (same refusals, same pairing rule, same run record), and
``fluid verify`` holds the table to that record. A build whose runner lands no single file
(dlt, Airbyte, Meltano) is refused by name. The catalogue is PyIceberg's SQLite one under
``tmp_path``, through the writer's own seam; nothing leaves the machine.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("pyarrow")
pytest.importorskip("sqlalchemy")
duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._acquisition_common import note_landed  # noqa: E402
from fluid_build.iac.iceberg_validation import validate_iceberg_bindings  # noqa: E402
from fluid_build.providers.local import iceberg_publish as publish_mod  # noqa: E402
from fluid_build.providers.local.planner import (  # noqa: E402
    local_iceberg_exposes,
    local_masking_exposes,
)
from tests._signed_run_records import write_signed  # noqa: E402

# The catalogue double, the console reader and the contract of the SQL-build tests: imported,
# not copied, so both suites read the same words and judge the same table.
from tests.providers.test_local_iceberg_apply import (  # noqa: E402,F401
    LANDING,
    NOTICE,
    _Catalogue,
    _closed_port,
    _contract,
    _Out,
    _project,
    _run_records,
    _write,
    catalogue,
    cli,
)

pytestmark = pytest.mark.unit

PRODUCT = "example.library_loans_v1"

ACQUISITION = {
    "id": "ingest_loans",
    "pattern": "acquisition",
    "engine": "duckdb",
    "outputs": ["loans"],
    "properties": {
        "source": {
            "kind": "filesystem",
            "mode": "full_refresh",
            "connection": {"uri": "@SOURCE@"},
            "reader": {"format": "csv"},
            "streams": ["loans"],
        },
        "sink": {"format": "parquet"},
    },
}
DBT = {
    "id": "model_loans",
    "pattern": "hybrid-reference",
    "engine": "dbt-duckdb",
    "repository": "./dbt",
    "outputs": ["loans"],
    "properties": {"model": "loans"},
}
SCRIPT = {
    "id": "script_loans",
    "pattern": "hybrid-reference",
    "engine": "python",
    "repository": "./scripts",
    "outputs": ["loans"],
    "properties": {"model": "ingest"},
}
SQL = {
    "id": "load_loans",
    "pattern": "embedded-logic",
    "engine": "sql",
    "outputs": ["loans"],
    "properties": {"sql": "SELECT 1::BIGINT AS loan_id, 'ada' AS member"},
}


def _landed(build: Dict[str, Any], **location: Any) -> Dict[str, Any]:
    """The contract of the SQL-build tests with ``build`` in place of its SQL build. The file a
    runner lands carries ``loan_id`` as a 64-bit integer, as DuckDB reads a CSV."""
    contract = _contract(**location)
    contract["builds"] = [build]
    contract["exposes"][0]["contract"]["schema"][0].update(type="bigint", required=True)
    return contract


def _with_source(build: Dict[str, Any]) -> Dict[str, Any]:
    source = Path("loans.csv").resolve()
    source.write_text("loan_id,member\n1,ada\n2,lin\n", encoding="utf-8")
    return json.loads(json.dumps(build).replace("@SOURCE@", str(source)))


def _parquet(path: Path, rows: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    try:
        con.execute(
            f"COPY (SELECT i::BIGINT AS loan_id, ['ada', 'lin'][i] AS member FROM "
            f"range(1, {rows + 1}) AS t(i)) TO '{path}' (FORMAT parquet)"
        )
    finally:
        con.close()


class _Runners:
    """Stand-ins for the runners that need a tool this suite does not install (dbt, a script):
    each records its calls and lands what it was told to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.build_runners.dbt import runner as dbt_runner
        from fluid_build.build_runners.python import runner as script_runner

        self.calls: List[str] = []
        self.land = True
        self.only: Optional[Set[str]] = None  # land for these builds only
        self.rc = 0
        self.path = LANDING  # where it lands, relative to the contract's directory
        self.reported: Optional[Tuple[int, str]] = None  # (rows landed, mode) it tells the run
        self.after: Optional[Callable[[Path], None]] = None  # what it does once it has landed

        def run(build: Dict[str, Any], _where: Path, contract_dir: Path, **_kw: Any) -> int:
            self.calls.append(str(build["id"]))
            if self.land and (self.only is None or build["id"] in self.only):
                _parquet(contract_dir / self.path)
            if self.after is not None:
                self.after(contract_dir)
            if self.reported is not None:
                note_landed(PRODUCT, str(build["id"]), *self.reported)
            return self.rc

        monkeypatch.setattr(dbt_runner, "resolve_dbt_project_path", lambda *_a: Path("."))
        monkeypatch.setattr(dbt_runner, "execute_dbt_build", run)
        monkeypatch.setattr(script_runner, "resolve_script_path", lambda *_a: Path("ingest.py"))
        monkeypatch.setattr(script_runner, "execute_build", run)


@pytest.fixture
def runners(monkeypatch: pytest.MonkeyPatch) -> _Runners:
    return _Runners(monkeypatch)


@pytest.fixture(autouse=True)
def _nothing_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a run noted of what it landed lasts as long as the process: each test starts clean."""
    from fluid_build.build_runners import _acquisition_common

    monkeypatch.setattr(_acquisition_common, "_LANDED", {})


@pytest.fixture(autouse=True)
def _extra_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing and refusal rows are about the contract: the extra counts as installed."""
    monkeypatch.setattr(publish_mod.importlib.util, "find_spec", lambda name: object())


# ── what the planner lists ──────────────────────────────────────────────────


@pytest.mark.parametrize("build", [ACQUISITION, DBT, SCRIPT, SQL], ids=lambda b: b["id"])
def test_every_build_a_runner_lands_a_file_for_writes_a_listed_expose(
    build: Dict[str, Any],
) -> None:
    listed = local_iceberg_exposes(_landed(build))
    assert [(position, e["exposeId"]) for position, e in listed] == [(0, "loans")]


@pytest.mark.parametrize(
    "build",
    [
        {"id": "sink", "pattern": "acquisition", "engine": "kafka-connect", "outputs": ["loans"]},
        {"id": "cdc", "pattern": "acquisition", "engine": "debezium", "outputs": ["loans"]},
        {
            "id": "stream",
            "engine": "spark",
            "outputs": ["loans"],
            "properties": {"sql": "SELECT 1", "parameters": {"spark": {"runtime": "local"}}},
        },
        {"id": "job", "engine": "flink", "outputs": ["loans"], "properties": {"sql": "SELECT 1"}},
    ],
    ids=["kafka-connect", "debezium", "spark", "flink"],
)
def test_a_runner_that_writes_the_table_itself_leaves_its_expose_unlisted(
    build: Dict[str, Any],
) -> None:
    assert local_iceberg_exposes(_landed(build)) == []


def test_a_duckdb_landing_is_still_left_to_the_masking_it_applies_at_landing() -> None:
    assert local_masking_exposes(_landed(ACQUISITION)) == []


# ── what validate refuses ───────────────────────────────────────────────────


@pytest.mark.parametrize("build", [ACQUISITION, DBT, SCRIPT], ids=lambda b: b["id"])
def test_the_refusals_of_a_sql_build_hold_for_a_landing_runner(build: Dict[str, Any]) -> None:
    errors, _ = validate_iceberg_bindings(_landed(build, partitionBy=["bed_id"]))
    assert len(errors) == 1 and "the local provider cannot write format iceberg" in errors[0]
    assert "partitioned table" in errors[0]


@pytest.mark.parametrize(
    "path, says",
    [
        (None, "names no binding.location.path"),
        ("runtime/store/loans.csv", "does not end in .parquet or .pq"),
        ("runtime/store/loans", "does not end in .parquet or .pq"),
    ],
    ids=["no-path", "csv-suffix", "no-suffix"],
)
@pytest.mark.parametrize("build", [ACQUISITION, DBT, SCRIPT], ids=lambda b: b["id"])
def test_a_landing_runner_writes_the_path_as_given_so_it_must_name_a_parquet_file(
    build: Dict[str, Any], path: Any, says: str
) -> None:
    errors, _ = validate_iceberg_bindings(_landed(build, path=path))
    assert len(errors) == 1, errors
    assert build["id"] in errors[0] and says in errors[0]


@pytest.mark.parametrize("engine", ["dlt", "airbyte", "meltano"])
def test_a_runner_that_lands_no_single_file_is_refused_by_name(engine: str) -> None:
    build = {"id": "ingest_loans", "pattern": "acquisition", "engine": engine, "outputs": ["loans"]}
    errors, _ = validate_iceberg_bindings(_landed(build))
    assert len(errors) == 1, errors
    assert "ingest_loans" in errors[0] and engine in errors[0] and "no single" in errors[0]


def test_a_parquet_expose_of_a_landing_runner_is_not_asked_for_a_catalogue() -> None:
    contract = _landed(ACQUISITION)
    contract["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "parquet",
        "location": {"path": str(LANDING)},
    }
    assert validate_iceberg_bindings(contract) == ([], [])
    assert local_iceberg_exposes(contract) == []


# ── apply --mode amend-and-build ────────────────────────────────────────────


def _publishes_once(cli: _Out, catalogue: _Catalogue, build_id: str) -> None:
    code, output = cli.apply("amend-and-build")
    assert code == 0, output
    assert [r["loan_id"] for r in catalogue.rows()] == [1, 2]
    (first,) = catalogue.table().snapshots()
    assert first.summary.operation.value == "append"
    assert first.summary["fluid.product"] == PRODUCT
    assert first.summary["fluid.build"] == build_id
    assert first.summary["fluid.contract-digest"].startswith("sha256:")
    assert "Published Iceberg table iceberg.loans (warehouse demo): 2 rows, snapshot " in output
    assert output.count(NOTICE) == 1

    # the publish has its own record, and it names the build that landed the file
    (record,) = _run_records(f"{build_id}.publish")
    assert record["state"] == "succeeded" and record["records_total"] == 2
    assert record["facets"]["landed_by"] == {"build": build_id}
    assert record["facets"]["iceberg_publish"]["snapshot_id"] == first.snapshot_id

    code, output = cli.apply("amend-and-build")
    assert code == 0, output
    assert len(catalogue.table().snapshots()) == 2
    assert catalogue.table().current_snapshot().summary.operation.value == "overwrite"


def test_an_acquisition_build_publishes_the_file_it_landed(
    cli: _Out, catalogue: _Catalogue
) -> None:
    _write(_landed(_with_source(ACQUISITION)))
    _publishes_once(cli, catalogue, "ingest_loans")
    # the runner's own record stays the newest one of its build
    runs = [r for r in _run_records("ingest_loans") if "iceberg_publish" in (r.get("facets") or {})]
    assert runs == []


@pytest.mark.parametrize("build", [DBT, SCRIPT], ids=lambda b: b["id"])
def test_a_dbt_or_script_build_publishes_the_file_it_landed(
    build: Dict[str, Any], cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    _write(_landed(build))
    _publishes_once(cli, catalogue, build["id"])
    assert runners.calls == [build["id"], build["id"]]


def test_a_failed_build_publishes_nothing(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    runners.rc = 1
    _write(_landed(DBT))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "Published Iceberg table" not in output
    assert not Path(".fluid/runs", PRODUCT, "model_loans.publish").exists()


def test_a_build_that_wrote_no_file_is_not_a_green_run(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    runners.land = False
    _write(_landed(DBT))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "did not write" in output and str(LANDING) in output
    assert "Published Iceberg table" not in output
    assert not Path(".fluid/runs", PRODUCT, "model_loans.publish").exists()


def test_a_file_an_earlier_run_left_is_not_published(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    _parquet(LANDING)
    runners.land = False
    _write(_landed(DBT))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "did not write" in output
    assert not Path(".fluid/runs", PRODUCT, "model_loans.publish").exists()
    with pytest.raises(Exception):  # noqa: B017 - the table was never created
        catalogue.table()


def test_an_unreachable_catalogue_stops_the_build_before_it_runs(
    cli: _Out, runners: _Runners
) -> None:
    _write(_landed(DBT, uri=f"http://127.0.0.1:{_closed_port()}/catalog"))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "cannot be reached" in output
    assert runners.calls == []
    assert not LANDING.exists()


def test_a_host_the_operator_has_not_listed_stops_the_build_before_it_runs(
    cli: _Out, runners: _Runners
) -> None:
    _write(_landed(DBT, uri="http://catalog.example.test:8181/catalog"))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "catalog.example.test" in output and "not listed" in output
    assert runners.calls == []


def test_a_runner_that_lands_no_single_file_stops_before_it_runs(cli: _Out, runners: _Runners):
    dlt = {"id": "ingest_loans", "pattern": "acquisition", "engine": "dlt", "outputs": ["loans"]}
    _write(_landed(dlt))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "ingest_loans" in output and "no single" in output
    assert runners.calls == []


# ── plan, verify ────────────────────────────────────────────────────────────


def test_plan_refuses_what_the_publish_could_not_send(cli: _Out) -> None:
    _write(_landed(ACQUISITION, partitionBy=["bed_id"]))

    code, output = cli.run("plan", "c.yaml", "--env", "dev", "--out", "plan.json")

    assert code != 0, output
    assert "partitioned table" in output


def test_verify_holds_the_table_to_the_record_of_its_publish(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    _write(_landed(DBT))
    code, output = cli.apply("amend-and-build")
    assert code == 0, output

    code, output = cli.run("verify", "c.yaml", "--env", "dev", "--strict")
    assert code == 0, output

    for record in Path(".fluid/runs").glob("*/*/runs/*.json"):
        if "iceberg_publish_expose" in record.read_text(encoding="utf-8"):
            record.unlink()
    code, output = cli.run("verify", "c.yaml", "--env", "dev", "--strict")
    assert code != 0, output
    assert (
        "no publish of iceberg.loans is recorded beside this contract. "
        "Run fluid apply --mode amend-and-build, then verify again."
    ) in output


def test_a_publish_record_never_stands_in_for_the_record_of_the_build(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    """The dbt gates of ``fluid verify`` read the newest record of a build: a publish record
    there would hide the build's own test results."""
    from fluid_build.cli._acquisition_stage_ext import latest_run_record

    _write(_landed(DBT))
    write_signed(
        Path.cwd(),
        PRODUCT,
        "model_loans",
        {"run_id": "20260101T000000Z-aaaa", "state": "succeeded", "facets": {"tests_total": 4}},
    )

    code, output = cli.apply("amend-and-build")

    assert code == 0, output
    assert [r["loan_id"] for r in catalogue.rows()] == [1, 2]
    newest = latest_run_record(Path.cwd(), PRODUCT, "model_loans")
    assert newest is not None and newest["facets"] == {"tests_total": 4}


# ── who writes the expose ───────────────────────────────────────────────────


def _without_outputs(build: Dict[str, Any], build_id: str) -> Dict[str, Any]:
    return {key: value for key, value in {**build, "id": build_id}.items() if key != "outputs"}


def test_a_build_that_names_no_outputs_beside_another_publishes_only_when_it_wrote(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    ingest, check = _without_outputs(DBT, "ingest_loans"), _without_outputs(SCRIPT, "check_loans")
    contract = _landed(ingest)
    contract["builds"] = [ingest, check]
    runners.only = {"ingest_loans"}
    _write(contract)

    code, output = cli.apply("amend-and-build")

    assert code == 0, output
    assert [r["loan_id"] for r in catalogue.rows()] == [1, 2]
    assert runners.calls == ["ingest_loans", "check_loans"]
    assert _run_records("ingest_loans.publish")
    assert not Path(".fluid/runs", PRODUCT, "check_loans.publish").exists()


def test_each_of_two_builds_that_name_the_expose_publishes_after_its_own_run(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    first, second = {**DBT, "id": "build_a"}, {**SCRIPT, "id": "build_b"}
    contract = _landed(first)
    contract["builds"] = [first, second]
    _write(contract)

    code, output = cli.apply("amend-and-build", "c.yaml", "--build-id", "build_a")

    assert code == 0, output
    assert runners.calls == ["build_a"] and len(catalogue.table().snapshots()) == 1
    code, output = cli.apply("amend-and-build")
    assert code == 0, output
    assert runners.calls == ["build_a", "build_a", "build_b"]
    assert _run_records("build_b.publish") and len(_run_records("build_a.publish")) == 2


def test_a_build_beside_a_spark_job_that_names_the_expose_is_not_taken_for_its_writer() -> None:
    spark = {
        "id": "stream_loans",
        "engine": "spark",
        "properties": {"sql": "SELECT 1", "parameters": {"spark": {"runtime": "local"}}},
    }
    prep = _without_outputs(SCRIPT, "prep_loans")
    contract = _landed(spark)
    contract["builds"] = [spark, prep]
    assert local_iceberg_exposes(contract) == []
    assert validate_iceberg_bindings(contract)[0] == []


@pytest.mark.parametrize(
    "build, says",
    [
        (
            {**ACQUISITION, "properties": {**ACQUISITION["properties"], "sink": {"format": "csv"}}},
            "writes csv",
        ),
        (
            {
                **ACQUISITION,
                "properties": {
                    **ACQUISITION["properties"],
                    "source": {**ACQUISITION["properties"]["source"], "streams": ["a", "b"]},
                },
            },
            "reads 2 streams",
        ),
    ],
    ids=["csv-sink", "two-streams"],
)
def test_a_duckdb_build_that_would_not_write_one_parquet_file_is_refused_before_it_runs(
    build: Dict[str, Any], says: str
) -> None:
    errors, _ = validate_iceberg_bindings(_landed(build))
    assert len(errors) == 1 and says in errors[0], errors


def test_a_duckdb_runner_lands_its_first_output_only() -> None:
    contract = _landed({**ACQUISITION, "outputs": ["loans", "other"]})
    other = json.loads(json.dumps(contract["exposes"][0]))
    other["exposeId"] = "other"
    other["binding"]["location"].update(table="other", path="runtime/store/other.parquet")
    contract["exposes"].append(other)
    assert [e["exposeId"] for _, e in local_iceberg_exposes(contract)] == ["loans"]


# ── the planner against the dispatcher ──────────────────────────────────────

_ON_AWS = {"execution": {"runtime": {"platform": "aws"}}}
_ON_DATABRICKS = {"execution": {"runtime": {"platform": "databricks"}}}
DISPATCH_MATRIX = {
    "dbt": {"id": "b", "engine": "dbt"},
    "dbt-duckdb": {"id": "b", "engine": "dbt-duckdb"},
    "dbt-on-databricks": {"id": "b", "engine": "dbt-databricks", **_ON_DATABRICKS},
    "python": {"id": "b", "engine": "python"},
    "no-engine": {"id": "b"},
    "glue-local": {"id": "b", "engine": "glue"},
    "glue-on-aws": {"id": "b", "engine": "glue", **_ON_AWS},
    "custom-local": {"id": "b", "engine": "custom"},
    "custom-on-aws": {"id": "b", "engine": "custom", **_ON_AWS},
    "duckdb-acquisition": {"id": "b", "engine": "duckdb", "pattern": "acquisition"},
    "duckdb-without-pattern": {"id": "b", "engine": "duckdb", "pattern": "hybrid-reference"},
    "dlt-acquisition": {"id": "b", "engine": "dlt", "pattern": "acquisition"},
    "kafka-connect": {"id": "b", "engine": "kafka-connect", "pattern": "acquisition"},
    "debezium": {"id": "b", "engine": "debezium", "pattern": "acquisition"},
    "spark-local-job": {
        "id": "b",
        "engine": "spark",
        "properties": {"parameters": {"spark": {"runtime": "local"}}},
    },
    "spark-without-runner": {"id": "b", "engine": "spark"},
    "flink": {"id": "b", "engine": "flink"},
    "lakeflow": {"id": "b", "engine": "lakeflow"},
    "inline-sql": {"id": "b", "engine": "sql", "properties": {"sql": "SELECT 1"}},
    "sql-without-sql": {"id": "b", "engine": "sql"},
}


@pytest.mark.parametrize("build", DISPATCH_MATRIX.values(), ids=list(DISPATCH_MATRIX))
def test_the_planner_agrees_with_the_dispatcher_on_which_builds_land_a_file(
    build: Dict[str, Any],
) -> None:
    from fluid_build.build_runners.base import _batch_runner_for
    from fluid_build.providers.local.planner import lands_local_file

    runs = _batch_runner_for(build)
    lands = runs is not None and (runs[1] in ("dbt", "python") or runs[0] == "duckdb builds")
    assert lands_local_file(build) is lands, (runs, build)


# ── the rest of the surface ─────────────────────────────────────────────────


def test_a_run_status_without_a_build_never_picks_the_folder_of_a_publish(tmp_path: Path) -> None:
    from fluid_build.cli.ops._cli import _autodiscover_build

    for name in ("ingest.publish", "zz_transform"):
        (tmp_path / "runs" / PRODUCT / name).mkdir(parents=True)
    assert _autodiscover_build(tmp_path, PRODUCT) == "zz_transform"


def test_a_path_no_file_can_have_is_a_file_that_is_not_there() -> None:
    from fluid_build.build_runners._runner_iceberg_publish import _snapshot

    assert _snapshot("runtime/a\x00.parquet") is None


def test_the_masking_refusal_advises_what_a_build_that_is_not_sql_can_do() -> None:
    contract = _landed(ACQUISITION)
    contract["exposes"][0]["policy"] = {
        "privacy": {"masking": [{"column": "member", "strategy": "hash"}]}
    }
    (error,) = validate_iceberg_bindings(contract)[0]
    assert "policy.privacy.masking" in error and "not a SQL build" in error
    assert "Keep policy.privacy.masking" in error and "remove" not in error.lower()


# ── where the publish may read ──────────────────────────────────────────────


def _outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    return outside


def test_a_path_outside_the_project_is_refused_before_the_build_runs(
    cli: _Out, catalogue: _Catalogue, runners: _Runners, tmp_path: Path
) -> None:
    _outside(tmp_path)
    runners.path = Path("../outside/loans.parquet")
    _write(_landed(DBT, path="../outside/loans.parquet"))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "resolves outside the directories it may read and write" in output
    assert runners.calls == [] and "Published Iceberg table" not in output


def test_a_link_in_the_project_that_leads_out_is_refused_before_the_build_runs(
    cli: _Out, catalogue: _Catalogue, runners: _Runners, tmp_path: Path
) -> None:
    Path("runtime").mkdir()
    Path("runtime/store").symlink_to(_outside(tmp_path), target_is_directory=True)
    _write(_landed(DBT))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "resolves outside the directories it may read and write" in output
    assert runners.calls == []


def test_a_path_the_build_turns_into_a_link_is_refused_before_it_is_read(
    cli: _Out, catalogue: _Catalogue, runners: _Runners, tmp_path: Path
) -> None:
    secret = _outside(tmp_path) / "elsewhere.parquet"

    def swap(contract_dir: Path) -> None:
        _parquet(secret)
        landing = contract_dir / LANDING
        landing.unlink()
        landing.symlink_to(secret)

    runners.after = swap
    _write(_landed(DBT))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "resolves outside the directories it may read and write" in output
    assert "Published Iceberg table" not in output
    assert not Path(".fluid/runs", PRODUCT, "model_loans.publish").exists()


def test_a_directory_the_operator_allows_is_read(
    cli: _Out,
    catalogue: _Catalogue,
    runners: _Runners,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = _outside(tmp_path)
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(allowed))
    runners.path = Path("../outside/loans.parquet")
    _write(_landed(DBT, path="../outside/loans.parquet"))

    code, output = cli.apply("amend-and-build")

    assert code == 0, output
    assert [r["loan_id"] for r in catalogue.rows()] == [1, 2]


# ── a run that landed nothing new ───────────────────────────────────────────


def _published_once(cli: _Out, catalogue: _Catalogue, runners: _Runners) -> None:
    _write(_landed(DBT))
    code, output = cli.apply("amend-and-build")
    assert code == 0, output
    assert len(catalogue.table().snapshots()) == 1


def test_an_incremental_run_that_landed_no_rows_leaves_the_table_as_it_is(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    _published_once(cli, catalogue, runners)
    runners.land, runners.reported = False, (0, "incremental_append")

    code, output = cli.apply("amend-and-build")

    assert code == 0, output
    assert "landed no new rows" in output and "iceberg.loans" in output
    assert len(catalogue.table().snapshots()) == 1


@pytest.mark.parametrize(
    "reported",
    [(5, "incremental_append"), (0, "full_refresh"), None],
    ids=["rows-landed", "full-refresh-of-nothing", "nothing-reported"],
)
def test_a_run_that_left_the_file_alone_without_landing_nothing_new_is_a_failure(
    cli: _Out, catalogue: _Catalogue, runners: _Runners, reported: Optional[Tuple[int, str]]
) -> None:
    _published_once(cli, catalogue, runners)
    runners.land, runners.reported = False, reported

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "did not write" in output
    assert len(catalogue.table().snapshots()) == 1


# ── who writes the expose, when one build says so ───────────────────────────


@pytest.mark.parametrize(
    "ingest",
    [
        {"id": "raw_loans", "pattern": "acquisition", "engine": "dlt"},
        {
            "id": "raw_loans",
            "pattern": "acquisition",
            "engine": "duckdb",
            "properties": {"source": {"streams": ["a", "b"]}},
        },
    ],
    ids=["dlt", "duckdb-two-streams"],
)
def test_a_build_the_expose_names_is_its_writer_over_an_ingest_that_names_nothing(
    ingest: Dict[str, Any],
) -> None:
    contract = _landed(DBT)
    contract["builds"] = [ingest, DBT]

    assert validate_iceberg_bindings(contract) == ([], [])
    ((_, expose),) = local_iceberg_exposes(contract)
    assert expose["exposeId"] == "loans"


def test_a_build_id_that_is_the_publish_folder_of_another_is_refused_before_anything_runs(
    cli: _Out, runners: _Runners
) -> None:
    clash = {**SCRIPT, "id": "model_loans.publish"}
    contract = _landed(DBT)
    contract["builds"] = [DBT, clash]
    _write(contract)

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "model_loans.publish" in output and "record" in output
    assert runners.calls == []


def test_a_run_record_notes_the_rows_and_the_mode_the_run_landed() -> None:
    """The note the publish reads is made by the runner as it records its run."""
    from types import SimpleNamespace

    from fluid_build.api.source import AcquisitionMode
    from fluid_build.build_runners._acquisition_common import last_landed, write_run_record

    store = SimpleNamespace(write_run_record=lambda *_args: None)

    def record(build_id: str, rows: Any, mode: Any) -> None:
        ctx = SimpleNamespace(
            product_id=PRODUCT, build_id=build_id, source=SimpleNamespace(mode=mode)
        )
        write_run_record(
            state_store=store, ctx=ctx, result=SimpleNamespace(records_total=rows), record_dict={}
        )

    record("by_value", 0, "incremental_append")
    record("by_enum", 7, AcquisitionMode.INCREMENTAL_DEDUP)
    record("no_count", None, "full_refresh")

    assert last_landed(PRODUCT, "by_value") == (0, "incremental_append")
    assert last_landed(PRODUCT, "by_enum") == (7, "incremental_dedup")
    assert last_landed(PRODUCT, "no_count") is None


def test_a_note_an_earlier_run_left_does_not_excuse_the_next_one(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    _published_once(cli, catalogue, runners)
    runners.land, runners.reported = False, (0, "incremental_append")
    code, output = cli.apply("amend-and-build")
    assert code == 0, output

    runners.reported = None  # this run says nothing, and the earlier note must not speak for it
    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "did not write" in output
    assert len(catalogue.table().snapshots()) == 1


def test_a_run_that_landed_no_rows_is_no_excuse_for_a_table_never_published(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    runners.land, runners.reported = False, (0, "incremental_append")
    _write(_landed(DBT))

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "did not write" in output and "keeps its last publish" not in output


def test_a_run_that_landed_no_rows_is_no_excuse_when_the_publish_is_not_on_record(
    cli: _Out, catalogue: _Catalogue, runners: _Runners
) -> None:
    _published_once(cli, catalogue, runners)
    for record in Path(".fluid/runs").glob("*/*/runs/*.json"):
        if "iceberg_publish_expose" in record.read_text(encoding="utf-8"):
            record.unlink()
    runners.land, runners.reported = False, (0, "incremental_append")

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "did not write" in output


@pytest.mark.parametrize("outputs", [[], None], ids=["empty-outputs", "no-outputs"])
def test_a_lone_build_with_no_outputs_still_writes_the_lone_expose(outputs: Any) -> None:
    build = {key: value for key, value in DBT.items() if key != "outputs"}
    if outputs is not None:
        build["outputs"] = outputs
    assert [e["exposeId"] for _, e in local_iceberg_exposes(_landed(build))] == ["loans"]
