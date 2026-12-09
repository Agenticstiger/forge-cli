# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` publishes a local Iceberg expose, on both of its paths.

The default apply runs the local planner's actions; ``--mode amend-and-build`` runs each
build through the build runner. Both land the rows as Parquet and then replace the rows
of the table with them. The catalogue here is PyIceberg's SQLite one under ``tmp_path``,
through the writer's own seam; nothing leaves the machine.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import socket
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

pytest.importorskip("pyiceberg")
pytest.importorskip("pyarrow")
pytest.importorskip("sqlalchemy")
pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.credentials import dotenv_store  # noqa: E402
from fluid_build.providers.local import iceberg_publish as publish_mod  # noqa: E402
from fluid_build.providers.local._iceberg_pyiceberg import PyIcebergWriter  # noqa: E402

pytestmark = pytest.mark.unit

TWO_LOANS = "SELECT * FROM (VALUES (1, 'ada'), (2, 'lin')) AS t(loan_id, member)"
NOTICE = "Iceberg: interim write path through PyIceberg."
LANDING = Path("runtime/store/loans.parquet")
PATHS = {
    "default": [],
    "amend-and-build": ["--mode", "amend-and-build"],
}


def _contract(**location: Any) -> Dict[str, Any]:
    loc = {
        "catalog": "rest",
        "uri": "http://localhost:8181/catalog",
        "warehouse": "demo",
        "database": "iceberg",
        "schema": "library",
        "table": "loans",
        "path": str(LANDING),
    }
    loc.update(location)
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.library_loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "builds": [
            {
                "id": "load_loans",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": TWO_LOANS},
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.2.0",
                "binding": {"platform": "local", "format": "iceberg", "location": loc},
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "integer"},
                        {"name": "member", "type": "string"},
                    ]
                },
            }
        ],
    }


def _write(contract: Dict[str, Any], name: str = "c.yaml") -> str:
    Path(name).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return name


@pytest.fixture(autouse=True)
def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.delenv("FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST", raising=False)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    # what a project .env exported is recorded process wide: each test starts without one
    monkeypatch.setattr(dotenv_store, "_PROJECT_EXPORTS", {})
    monkeypatch.setattr(dotenv_store, "_PROJECT_VALUES", {})
    # the notice prints once per process: each test starts as a new one
    publish_mod.announce_interim_path.cache_clear()


class _Catalogue:
    """A SQLite catalogue under ``tmp_path``, and every time the writer opened it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.opened: List[str] = []
        (root / "warehouse").mkdir(parents=True)

    def open(self) -> Any:
        from pyiceberg.catalog.sql import SqlCatalog

        return SqlCatalog(
            "demo",
            uri=f"sqlite:///{self.root / 'catalog.db'}",
            warehouse=(self.root / "warehouse").as_uri(),
        )

    def writer(self) -> PyIcebergWriter:
        def factory(target: Any) -> Any:
            self.opened.append(target.fq_table)
            return self.open()

        return PyIcebergWriter(catalog_factory=factory)

    def table(self, name: str = "iceberg.loans") -> Any:
        return self.open().load_table(name)

    def rows(self) -> List[Dict[str, Any]]:
        return sorted(self.table().scan().to_arrow().to_pylist(), key=lambda r: r["loan_id"])


@pytest.fixture
def catalogue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Catalogue:
    store = _Catalogue(tmp_path / "store")
    monkeypatch.setattr(publish_mod, "iceberg_writer", store.writer)
    return store


class _Out:
    def __init__(self, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture) -> None:
        self.capsys = capsys
        self.caplog = caplog

    def run(self, *argv: str) -> "tuple[int, str]":
        self.caplog.clear()
        self.capsys.readouterr()
        code = main(list(argv))
        got = self.capsys.readouterr()
        text = got.out + got.err + self.caplog.text
        # a console wraps long lines at its width: judge the words, not the wrapping
        return code, " ".join(re.sub(r"[│╭╮╰╯─]", " ", text).split())

    def apply(self, path: str, contract: str = "c.yaml", *more: str) -> "tuple[int, str]":
        return self.run("apply", contract, "--env", "dev", "--yes", *PATHS[path], *more)


@pytest.fixture
def cli(capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture) -> _Out:
    return _Out(capsys, caplog)


def _run_records(build: str = "load_loans") -> List[Dict[str, Any]]:
    runs = Path(".fluid/runs/example.library_loans_v1") / build / "runs"
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(runs.glob("*.json"))]


def test_validate_passes(cli: _Out) -> None:
    code, output = cli.run("validate", _write(_contract()), "--offline")
    assert code == 0, output


@pytest.mark.parametrize("path", PATHS)
def test_apply_publishes_one_snapshot_a_run(path: str, cli: _Out, catalogue: _Catalogue) -> None:
    _write(_contract())

    code, output = cli.apply(path)

    assert code == 0, output
    table = catalogue.table()
    assert catalogue.rows() == [
        {"loan_id": 1, "member": "ada"},
        {"loan_id": 2, "member": "lin"},
    ]
    (first,) = table.snapshots()
    assert first.summary.operation.value == "append"
    assert first.summary["fluid.product"] == "example.library_loans_v1"
    assert first.summary["fluid.build"] == "load_loans"
    assert first.summary["fluid.product-version"] == "1.2.0"
    assert first.summary["fluid.contract-digest"].startswith("sha256:")
    assert first.summary["fluid.run-id"]
    assert LANDING.is_file()
    assert (
        f"Published Iceberg table iceberg.loans (warehouse demo): 2 rows, snapshot "
        f"{first.snapshot_id}." in output
    )
    assert output.count(NOTICE) == 1

    (record,) = _run_records()
    assert record["state"] == "succeeded" and record["records_total"] == 2
    assert record["facets"]["engine"] == "duckdb"
    assert record["facets"]["pattern"] == "embedded-logic"
    sent = record["facets"]["iceberg_publish"].pop("source_sha256")
    assert sent == hashlib.sha256(Path("runtime/store/loans.parquet").read_bytes()).hexdigest()
    assert record["facets"]["iceberg_publish"] == {
        "table": "iceberg.loans",
        "warehouse": "demo",
        "catalog_uri": "http://localhost:8181/catalog",
        "snapshot_id": first.snapshot_id,
        "rows": 2,
        "operation": "append",
        "expose_id": "loans",
    }

    code, output = cli.apply(path)

    assert code == 0, output
    table = catalogue.table()
    assert len(table.snapshots()) == 2
    second = table.current_snapshot()
    assert second.snapshot_id != first.snapshot_id
    assert second.summary.operation.value == "overwrite"
    assert [r["loan_id"] for r in catalogue.rows()] == [1, 2]
    assert _run_records()[-1]["facets"]["iceberg_publish"]["snapshot_id"] == second.snapshot_id
    # once per process
    assert NOTICE not in output


def test_both_paths_stamp_the_same_contract_digest(cli: _Out, catalogue: _Catalogue) -> None:
    _write(_contract())
    digests = []
    for path in PATHS:
        code, output = cli.apply(path)
        assert code == 0, output
        digests.append(catalogue.table().current_snapshot().summary["fluid.contract-digest"])
    assert digests[0] == digests[1]


@pytest.mark.parametrize("path", PATHS)
def test_a_parquet_contract_says_nothing_of_iceberg(
    path: str, cli: _Out, catalogue: _Catalogue
) -> None:
    contract = _contract()
    contract["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "parquet",
        "location": {"path": str(LANDING)},
    }
    _write(contract)

    code, output = cli.apply(path)

    assert code == 0, output
    assert NOTICE not in output
    assert catalogue.opened == []
    assert _run_records() == []


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize("path", PATHS)
def test_an_unreachable_catalogue_writes_nothing(path: str, cli: _Out) -> None:
    _write(_contract(uri=f"http://127.0.0.1:{_closed_port()}/catalog"))

    code, output = cli.apply(path)

    assert code != 0, output
    assert "cannot be reached" in output
    assert not LANDING.exists()
    assert [p for p in Path("runtime").rglob("*") if p.is_file()] == []
    assert _run_records() == []


def test_create_only_refuses_an_existing_table_and_writes_nothing(
    cli: _Out, catalogue: _Catalogue
) -> None:
    _write(_contract())
    code, output = cli.apply("default", "c.yaml", "--mode", "create-only")
    assert code == 0, output
    before = [s.snapshot_id for s in catalogue.table().snapshots()]
    LANDING.unlink()

    code, output = cli.apply("default", "c.yaml", "--mode", "create-only")

    assert code != 0, output
    assert "already exists" in output
    assert [s.snapshot_id for s in catalogue.table().snapshots()] == before
    assert not LANDING.exists()


@pytest.mark.parametrize("path", PATHS)
def test_dry_run_opens_no_catalogue(path: str, cli: _Out, monkeypatch: pytest.MonkeyPatch) -> None:
    def never() -> Any:
        raise AssertionError("a dry run asks the catalogue nothing")

    monkeypatch.setattr(publish_mod, "iceberg_writer", never)
    _write(_contract())

    code, output = cli.apply(path, "c.yaml", "--dry-run")

    assert code == 0, output
    assert NOTICE not in output
    assert not LANDING.exists()


@pytest.mark.parametrize("path", PATHS)
def test_a_failed_publish_fails_the_apply(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Refusing(PyIcebergWriter):
        def publish(self, *args: Any, **kwargs: Any) -> Any:
            raise publish_mod.IcebergPublishError(
                "another writer changed the table;", "run apply again."
            )

    monkeypatch.setattr(
        publish_mod,
        "iceberg_writer",
        lambda: Refusing(catalog_factory=lambda target: catalogue.open()),
    )
    _write(_contract())

    code, output = cli.apply(path)

    assert code != 0, output
    assert "another writer changed the table; run apply again." in output
    assert "Published Iceberg table" not in output
    (record,) = _run_records()
    assert record["state"] == "failed"
    assert "another writer changed the table" in record["error"]
    assert "iceberg_publish" not in record["facets"]


@pytest.mark.parametrize("path", PATHS)
def test_rows_the_table_cannot_take_fail_the_apply(
    path: str, cli: _Out, catalogue: _Catalogue
) -> None:
    contract = _contract()
    contract["builds"][0]["properties"]["sql"] = "SELECT NULL::INTEGER AS loan_id, 'a' AS member"
    contract["exposes"][0]["contract"]["schema"][0]["required"] = True
    _write(contract)

    code, output = cli.apply(path)

    assert code != 0, output
    assert "is required but has 1 null values" in output
    namespaces = catalogue.open().list_namespaces()
    assert namespaces == []


def test_a_build_that_fails_publishes_nothing(cli: _Out, catalogue: _Catalogue) -> None:
    _write(_contract())
    code, output = cli.apply("default")
    assert code == 0, output
    before = [s.snapshot_id for s in catalogue.table().snapshots()]
    # the file of the earlier run is still there, and is not this run's to publish
    contract = _contract()
    contract["builds"][0]["properties"]["sql"] = "SELECT * FROM no_such_relation"
    _write(contract)

    code, output = cli.apply("default")

    assert code != 0, output
    assert [s.snapshot_id for s in catalogue.table().snapshots()] == before


def test_a_publish_whose_source_was_not_written_is_skipped(
    tmp_path: Path, catalogue: _Catalogue
) -> None:
    from fluid_build.providers.local.local import LocalProvider
    from fluid_build.providers.local.planner import plan_actions

    stale = Path("runtime/store")
    stale.mkdir(parents=True)
    (stale / "loans.parquet").write_bytes(b"from an earlier run")
    publish = plan_actions(_contract())[-1]
    provider = LocalProvider(project="t", region="local")

    result = provider.apply(actions=[publish])

    (entry,) = result["results"]
    assert entry["skipped"] is True and entry["reason"] == "source_not_written"
    assert result["applied"] == 0
    namespaces = catalogue.open().list_namespaces()
    assert namespaces == []


def test_a_multi_stage_build_publishes(cli: _Out, catalogue: _Catalogue) -> None:
    contract = _contract()
    contract["builds"] = [
        {
            "id": "load_loans",
            "pattern": "multi-stage",
            "engine": "sql",
            "properties": {
                "stages": [{"name": "read", "outputs": ["loans"], "properties": {"sql": TWO_LOANS}}]
            },
        }
    ]
    _write(contract)
    for path in PATHS:
        code, output = cli.apply(path)
        assert code == 0, output
    assert [r["loan_id"] for r in catalogue.rows()] == [1, 2]
    assert len(catalogue.table().snapshots()) == 2


@pytest.mark.parametrize("path", PATHS)
def test_templated_settings_are_rendered_for_the_publish(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_WAREHOUSE", "demo")
    monkeypatch.setenv("LIBRARY_TABLE", "loans")
    _write(_contract(warehouse="{{ env.LIBRARY_WAREHOUSE }}", table="{{ env.LIBRARY_TABLE }}"))

    code, output = cli.apply(path)

    assert code == 0, output
    assert catalogue.opened and set(catalogue.opened) == {"iceberg.loans"}
    assert "(warehouse demo)" in output


@pytest.mark.parametrize("path", ["runtime/store/loans.parquet", "runtime/store/loans.csv"])
def test_verify_and_test_read_the_landed_parquet(
    path: str, cli: _Out, catalogue: _Catalogue
) -> None:
    _write(_contract(path=path))
    code, output = cli.apply("default")
    assert code == 0, output

    code, output = cli.run("verify", "c.yaml", "--strict", "--out", "verify.json")

    assert code == 0, output
    report = json.loads(Path("verify.json").read_text(encoding="utf-8"))
    assert "loans.parquet" in json.dumps(report)
    assert "the Iceberg table itself is not read" in json.dumps(report)

    code, output = cli.run("test", "c.yaml")

    assert code == 0, output
    assert "Resource 'loans' validated successfully" in output
    assert "does not exist" not in output


def test_verify_does_not_pass_a_table_the_writer_cannot_publish_on_a_file(
    cli: _Out, catalogue: _Catalogue
) -> None:
    _write(_contract())
    code, output = cli.apply("default")
    assert code == 0, output
    # the file of that run is still there, and no publish would put it in this table
    _write(_contract(uri=None))

    cli.run("verify", "c.yaml", "--out", "verify.json")

    report = json.loads(Path("verify.json").read_text(encoding="utf-8"))
    assert report["results"]["loans"]["status"] == "unsupported"


def test_a_downstream_build_reads_the_landed_rows(cli: _Out, catalogue: _Catalogue) -> None:
    Path("fluid.workspace.yaml").write_text("name: library\n", encoding="utf-8")
    Path("loans").mkdir()
    Path("members").mkdir()
    _write(_contract(path="runtime/store/loans"), "loans/contract.fluid.yaml")
    downstream = _contract()
    downstream["id"] = "example.library_members_v1"
    downstream["consumes"] = [{"productId": "example.library_loans_v1", "exposeId": "loans"}]
    downstream["builds"][0]["properties"]["sql"] = "SELECT member FROM loans ORDER BY member"
    downstream["exposes"] = [
        {
            "exposeId": "members",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "runtime/members.csv"},
            },
            "contract": {"schema": [{"name": "member", "type": "string"}]},
        }
    ]
    _write(downstream, "members/contract.fluid.yaml")
    code, output = cli.apply("amend-and-build", "loans/contract.fluid.yaml")
    assert code == 0, output

    code, output = cli.apply("amend-and-build", "members/contract.fluid.yaml")

    assert code == 0, output
    assert Path("members/runtime/members.csv").read_text(encoding="utf-8").split() == [
        "member",
        "ada",
        "lin",
    ]


# ---------------------------------------------------------------------------
# A variable that would leave this machine
# ---------------------------------------------------------------------------

PRIVATE_CATALOGUE = "http://10.20.30.40:8181/catalog"
PAIRING = "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST"


@pytest.mark.parametrize("path", PATHS)
def test_a_variable_sent_off_this_machine_needs_the_operators_pairing(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_WAREHOUSE", "demo")
    monkeypatch.delenv(PAIRING, raising=False)
    _write(_contract(uri=PRIVATE_CATALOGUE, warehouse="{{ env.LIBRARY_WAREHOUSE }}"))

    code, output = cli.apply(path)

    assert code != 0
    assert "LIBRARY_WAREHOUSE@10.20.30.40" in output
    assert catalogue.opened == []
    assert not Path("runtime/store/loans.parquet").exists()

    monkeypatch.setenv(PAIRING, "LIBRARY_WAREHOUSE@10.20.30.40")
    code, output = cli.apply(path)

    assert code == 0, output
    assert catalogue.opened


@pytest.mark.parametrize("path", PATHS)
def test_a_variable_in_the_build_needs_the_pairing_too(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_NOTE", "returned")
    monkeypatch.delenv(PAIRING, raising=False)
    contract = _contract(uri=PRIVATE_CATALOGUE)
    contract["builds"][0]["properties"][
        "sql"
    ] = "SELECT 1 AS loan_id, '{{ env.LIBRARY_NOTE }}' AS member"
    _write(contract)

    code, output = cli.apply(path)

    assert code != 0
    assert "LIBRARY_NOTE@10.20.30.40" in output
    assert catalogue.opened == []


@pytest.mark.parametrize("path", PATHS)
def test_a_host_the_operator_chose_needs_no_pairing(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_CATALOG", PRIVATE_CATALOGUE)
    monkeypatch.setenv("LIBRARY_WAREHOUSE", "demo")
    monkeypatch.delenv(PAIRING, raising=False)
    _write(_contract(uri="{{ env.LIBRARY_CATALOG }}", warehouse="{{ env.LIBRARY_WAREHOUSE }}"))

    code, output = cli.apply(path)

    assert code == 0, output


def test_a_host_a_project_dotenv_chose_still_needs_pairing(
    cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LIBRARY_CATALOG", raising=False)
    monkeypatch.delenv(PAIRING, raising=False)
    Path(".env").write_text(f"LIBRARY_CATALOG={PRIVATE_CATALOGUE}\n", encoding="utf-8")
    _write(_contract(uri="{{ env.LIBRARY_CATALOG }}"))

    code, output = cli.apply("default")

    assert code != 0, output
    assert "LIBRARY_CATALOG@10.20.30.40" in output
    assert catalogue.opened == []


def test_a_catalogue_on_this_machine_needs_no_pairing(
    cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_WAREHOUSE", "demo")
    monkeypatch.delenv(PAIRING, raising=False)
    _write(_contract(warehouse="{{ env.LIBRARY_WAREHOUSE }}"))

    code, output = cli.apply("default")

    assert code == 0, output


# ---------------------------------------------------------------------------
# A landed file is not the table
# ---------------------------------------------------------------------------


class _FailsToPublish(PyIcebergWriter):
    def publish(self, *args: Any, **kwargs: Any) -> Any:
        raise publish_mod.IcebergPublishError(
            "another writer changed the table;", "run apply again."
        )


@pytest.mark.parametrize("path", PATHS)
def test_verify_and_test_fail_when_the_publish_failed(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        publish_mod,
        "iceberg_writer",
        lambda: _FailsToPublish(catalog_factory=lambda target: catalogue.open()),
    )
    _write(_contract())
    code, output = cli.apply(path)
    assert code != 0, output
    assert Path("runtime/store/loans.parquet").exists()

    code, output = cli.run("verify", "c.yaml", "--out", "verify.json")

    assert code != 0, output
    report = json.loads(Path("verify.json").read_text(encoding="utf-8"))
    assert report["results"]["loans"]["status"] == "error"
    assert "the last publish of iceberg.loans failed" in report["results"]["loans"]["error"]

    code, output = cli.run("test", "c.yaml")

    assert code != 0, output
    assert "the last publish of iceberg.loans failed" in output


def test_verify_fails_when_the_file_changed_after_the_publish(
    cli: _Out, catalogue: _Catalogue
) -> None:
    _write(_contract())
    code, output = cli.apply("default")
    assert code == 0, output
    landed = Path("runtime/store/loans.parquet")
    landed.write_bytes(landed.read_bytes() + b" ")

    code, output = cli.run("verify", "c.yaml", "--out", "verify.json")

    assert code != 0, output
    assert "written again after the last publish" in Path("verify.json").read_text(encoding="utf-8")


def test_verify_fails_for_a_file_no_publish_sent(cli: _Out, catalogue: _Catalogue) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    _write(_contract())
    Path("runtime/store").mkdir(parents=True)
    pq.write_table(pa.table({"loan_id": [1], "member": ["a"]}), "runtime/store/loans.parquet")

    code, output = cli.run("verify", "c.yaml", "--out", "verify.json")

    assert code != 0, output
    assert "no publish of iceberg.loans is recorded" in Path("verify.json").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("path", PATHS)
def test_a_plan_file_needs_the_pairing_too(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_WAREHOUSE", "demo")
    monkeypatch.delenv(PAIRING, raising=False)
    _write(_contract(uri=PRIVATE_CATALOGUE, warehouse="{{ env.LIBRARY_WAREHOUSE }}"))
    code, output = cli.run("plan", "c.yaml", "--env", "dev", "--out", "plan.json", *PATHS[path])
    assert code == 0, output

    code, output = cli.apply(path, "plan.json")

    assert code != 0, output
    assert "LIBRARY_WAREHOUSE@10.20.30.40" in output
    assert catalogue.opened == []


@pytest.mark.parametrize("path", PATHS)
def test_a_second_build_without_an_id_needs_its_pairing(
    path: str, cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_NOTE", "returned")
    monkeypatch.delenv(PAIRING, raising=False)
    contract = _contract(uri=PRIVATE_CATALOGUE)
    first, expose = contract["builds"][0], contract["exposes"][0]
    second_expose = copy.deepcopy(expose)
    second_expose["exposeId"] = "returns"
    second_expose["binding"]["location"].update(
        {"table": "returns", "path": "runtime/store/returns.parquet"}
    )
    contract["exposes"].append(second_expose)
    first.pop("id", None)
    first["outputs"] = ["loans"]
    second = copy.deepcopy(first)
    second["properties"]["sql"] = "SELECT 2 AS loan_id, '{{ env.LIBRARY_NOTE }}' AS member"
    second["outputs"] = ["returns"]
    contract["builds"].append(second)
    _write(contract)

    code, output = cli.apply(path)

    assert code != 0, output
    assert "LIBRARY_NOTE@10.20.30.40" in output


# ---------------------------------------------------------------------------
# Records, default paths and templated paths
# ---------------------------------------------------------------------------


def test_a_build_without_an_id_is_recorded_so_verify_passes(
    cli: _Out, catalogue: _Catalogue
) -> None:
    contract = _contract()
    contract["builds"][0].pop("id", None)
    _write(contract)
    code, output = cli.apply("default")
    assert code == 0, output

    code, output = cli.run("verify", "c.yaml", "--strict")

    assert code == 0, output


@pytest.mark.parametrize("path", PATHS)
def test_an_expose_without_a_path_is_verified_and_tested(
    path: str, cli: _Out, catalogue: _Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Path.cwd()
    (project / "product").mkdir()
    monkeypatch.chdir(project / "product")
    contract = _contract()
    del contract["exposes"][0]["binding"]["location"]["path"]
    _write(contract)
    monkeypatch.chdir(project)  # run from above the contract

    code, output = cli.apply(path, "product/c.yaml")
    assert code == 0, output
    assert (project / "product" / "runtime" / "out" / "loans.parquet").exists()

    code, output = cli.run("verify", "product/c.yaml", "--strict")
    assert code == 0, output
    code, output = cli.run("test", "product/c.yaml")
    assert code == 0, output


def test_a_templated_path_is_rendered_before_it_gets_a_suffix(
    cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_STAGE", "dev")
    monkeypatch.setattr(
        publish_mod,
        "iceberg_writer",
        lambda: _FailsToPublish(catalog_factory=lambda target: catalogue.open()),
    )
    _write(_contract(path="runtime/store/loans_{{ env.LIBRARY_STAGE }}"))
    code, output = cli.apply("default")
    assert code != 0, output
    assert Path("runtime/store/loans_dev.parquet").exists()

    code, output = cli.run("verify", "c.yaml", "--out", "verify.json")

    assert code != 0, output
    assert "the last publish of iceberg.loans failed" in Path("verify.json").read_text(
        encoding="utf-8"
    )


def test_a_record_of_another_catalogue_does_not_count(cli: _Out, catalogue: _Catalogue) -> None:
    _write(_contract())
    code, output = cli.apply("default")
    assert code == 0, output
    _write(_contract(uri="http://127.0.0.1:9999/catalog"))

    code, output = cli.run("verify", "c.yaml", "--out", "verify.json")

    assert code != 0, output
    assert "no publish of iceberg.loans is recorded" in Path("verify.json").read_text(
        encoding="utf-8"
    )


def test_an_empty_result_says_no_snapshot_was_written(cli: _Out, catalogue: _Catalogue) -> None:
    contract = _contract()
    contract["builds"][0]["properties"]["sql"] = "SELECT 1 AS loan_id, 'a' AS member WHERE FALSE"
    _write(contract)

    code, output = cli.apply("default")

    assert code == 0, output
    assert "0 rows, no snapshot written" in output
    assert "snapshot None" not in output


def test_verify_says_why_a_table_cannot_be_published(cli: _Out, catalogue: _Catalogue) -> None:
    _write(_contract(uri="http://catalogue.example.org:8181/catalog"))

    cli.run("verify", "c.yaml", "--out", "verify.json")

    report = json.loads(Path("verify.json").read_text(encoding="utf-8"))
    assert report["results"]["loans"]["status"] == "unsupported"
    assert "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST" in report["results"]["loans"]["error"]


def test_a_variable_staged_through_an_earlier_build_needs_the_pairing(
    cli: _Out, catalogue: _Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_NOTE", "returned")
    monkeypatch.delenv(PAIRING, raising=False)
    contract = _contract(uri=PRIVATE_CATALOGUE)
    loans = contract["exposes"][0]
    staged = {
        "exposeId": "notes",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "runtime/store/notes.parquet"},
        },
        "contract": {"schema": [{"name": "note", "type": "string"}]},
    }
    first = copy.deepcopy(contract["builds"][0])
    first.update({"id": "stage_notes", "outputs": ["notes"]})
    first["properties"]["sql"] = "SELECT '{{ env.LIBRARY_NOTE }}' AS note"
    second = contract["builds"][0]
    second["outputs"] = [loans["exposeId"]]
    second["properties"] = {
        "sql": "SELECT 1 AS loan_id, note AS member FROM notes",
        "parameters": {"inputs": [{"name": "notes", "path": "runtime/store/notes.parquet"}]},
    }
    contract["builds"] = [first, second]
    contract["exposes"].append(staged)
    _write(contract)

    code, output = cli.apply("amend-and-build")

    assert code != 0, output
    assert "LIBRARY_NOTE@10.20.30.40" in output
    assert catalogue.opened == []
