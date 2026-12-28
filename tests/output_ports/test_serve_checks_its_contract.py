# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid mcp output-port serve` starts with a contract that passes the schema check.

The contract is read with its overlay and checked offline, and one that fails stops the start
before a port, an engine or an audit file. `doctor` reports the same check as one of its own.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main, mcp_output_port
from fluid_build.cli._common import CLIError
from tests.build_runners.test_connector_names import _build
from tests.output_ports._serve_harness import serve_runner

pytest.importorskip("duckdb")


def _contract(**more: Any) -> Dict[str, Any]:
    expose = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": "loans.csv", "table": "loans"},
        },
        "contract": {"schema": [{"name": "title", "type": "STRING"}]},
        **more,
    }
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "town.library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk", "email": "desk@example.org"}},
        "exposes": [expose],
    }


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "loans.csv").write_text("title\nGarden\n", encoding="utf-8")
    return tmp_path / "loans.fluid.yaml"


@pytest.fixture
def serve(path: Path, tmp_path: Path, monkeypatch: Any, capsys: Any) -> Any:
    def run(contract: Dict[str, Any], transport: str = "stdio", **flags: Any) -> Any:
        path.write_text(yaml.safe_dump(contract), encoding="utf-8")
        return serve_runner(tmp_path, monkeypatch, capsys, path)(transport, **flags)

    return run


def _without_name() -> Dict[str, Any]:
    contract = _contract()
    del contract["name"]
    return contract


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize(
    ("contract", "reason"),
    [
        (_without_name(), "'name' is a required"),
        ({**_contract(), "fluidVersion": "9.9.9"}, "9.9.9"),
        ({**_contract(), "fluidVersion": "0.5.7"}, "0.5.7"),
    ],
    ids=["a required field left out", "an unknown version", "a version before 0.7"],
)
def test_nothing_starts(
    serve: Any, tmp_path: Path, contract: Any, reason: str, transport: str
) -> None:
    code, said, started = serve(contract, transport)
    assert code == 1 and started == []
    assert "refusing to serve" in said and reason in said and "fluid validate" in said
    assert not (tmp_path / "audit").exists()


def test_the_refusal_leaves_standard_output_to_the_client(
    path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("mcp")
    path.write_text(yaml.safe_dump(_without_name()), encoding="utf-8")
    capsys.readouterr()
    assert main(["mcp", "output-port", "serve", str(path)]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and "'name' is a required" in printed.err


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_a_contract_that_passes_starts(serve: Any, transport: str) -> None:
    code, said, started = serve(_contract(), transport)
    assert code == 0, said
    assert len(started) == 1


def test_the_contract_is_checked_with_its_overlay(serve: Any, tmp_path: Path) -> None:
    (tmp_path / "overlays").mkdir()
    overlay = tmp_path / "overlays" / "prod.yaml"
    overlay.write_text("fluidVersion: '9.9.9'\n", encoding="utf-8")
    assert serve(_contract())[0] == 0
    code, said, _ = serve(_contract(), env="prod")
    assert code == 1 and "9.9.9" in said

    overlay.write_text("name: Loans\n", encoding="utf-8")
    assert serve(_without_name(), env="prod")[0] == 0


def test_a_filter_needs_the_version_that_knows_it(serve: Any) -> None:
    filters = [{"principal": "group:desk@example.org", "where": "title = 'Garden'"}]
    contract = _contract(policy={"authz": {"rowFilters": filters}})
    code, said, _ = serve({**contract, "fluidVersion": "0.7.5"})
    assert code == 1 and "'rowFilters' was unexpected" in said
    # With the version raised, the start goes on to its own question: who asks?
    code, said, started = serve(contract)
    assert code == 2 and "carries no verified identity" in said and not started


def test_a_database_file_is_named_where_the_schema_takes_it(serve: Any, tmp_path: Path) -> None:
    import duckdb

    duckdb.connect(str(tmp_path / "library.duckdb")).close()
    contract = _contract()
    binding = contract["exposes"][0]["binding"]
    binding["location"] = {"table": "loans", "dbFile": "library.duckdb"}
    code, said, _ = serve(contract)
    assert code == 1 and "'dbFile' was unexpected" in said
    assert "Name dbFile in binding.properties." in said and "ATHENA" not in said

    binding["location"] = {"table": "loans"}
    binding["properties"] = {"dbFile": "library.duckdb"}
    assert serve(contract)[0] == 0


def test_where_athena_writes_is_said_in_a_variable(serve: Any) -> None:
    contract = _contract()
    location = {"database": "library", "table": "loans", "outputLocation": "s3://library-results/"}
    contract["exposes"][0]["binding"] = {
        "platform": "aws",
        "format": "athena_table",
        "location": location,
    }
    code, said, started = serve(contract)
    assert code == 1 and not started
    assert "Set ATHENA_OUTPUT_LOCATION instead of outputLocation." in said


def test_what_only_a_local_apply_refuses_is_served(serve: Any) -> None:
    """A rule the local apply cannot check when it writes the file: nothing is written here."""
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

    rule = {"column": "title", "strategy": "k_anonymity", "params": {"k": 5}}
    contract = _contract(policy={"privacy": {"masking": [rule]}})
    contract["builds"] = [
        {
            "id": "load",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "select 'Garden' as title"},
        }
    ]
    with pytest.raises(CLIError, match="local_masking_unapplied"):
        _gate_contract_for_plan_or_apply(contract, logging.getLogger("test"), command="plan")
    refusal = mcp_output_port._contract_refusal(
        contract, logging.getLogger("test"), command="mcp output-port serve"
    )
    assert refusal is None


def _ingest(build_id: str, engine: str = "kafka-connect", **settings: Any) -> Dict[str, Any]:
    return {**_build(build_id, engine, **settings), "outputs": ["loans"]}


def _served_before(kind: str) -> Dict[str, Any]:
    """A contract that an earlier release served and that ``fluid plan`` refuses for a build, or
    for an expose that is not the one served."""
    contract = _contract()
    if kind == "a bucket written as an address":
        location = {"bucket": "s3://library-lake", "path": "fines/", "database": "library"}
        fines = _contract()["exposes"][0]
        fines["exposeId"] = "fines"
        fines["binding"] = {
            "platform": "aws",
            "format": "parquet",
            "location": {**location, "table": "fines", "region": "eu-central-1"},
        }
        contract["exposes"].append(fines)
    elif kind == "a data profile bound as a table":
        fixture = Path(__file__).parents[1] / "fixtures/contracts/data_profile"
        profiled = yaml.safe_load((fixture / "library_loans_077.yaml").read_text("utf-8"))
        profiled["exposes"][1]["binding"]["location"]["table"] = "loans_profile"
        contract = {**profiled, "exposes": [*contract["exposes"], *profiled["exposes"]]}
        contract["exposes"][0]["exposeId"] = "shelf"
    elif kind == "an image signature":
        signature = {"image_signature": {"verifier": "cosign", "publicKey": "kms://library/key"}}
        contract["builds"] = [_ingest("loans", **signature)]
    elif kind == "one connector name for two builds":
        contract["builds"] = [_ingest("loans"), _ingest("fines")]
    elif kind == "one id for two builds":
        contract["builds"] = [
            _ingest("loans", connector_name="desk-loans"),
            _ingest("loans", connector_name="desk-fines"),
        ]
    else:
        assert kind == "a sink that does not say what it does with changes"
        contract["fluidVersion"] = "0.7.7"
        fines = _contract()["exposes"][0]
        fines["exposeId"] = "fines"
        fines["binding"] = {
            "platform": "aws",
            "format": "iceberg",
            "location": {
                **{"bucket": "library-lake", "region": "eu-central-1"},
                **{"database": "library", "table": "fines"},
            },
        }
        fines["contract"]["schema"][0]["semanticType"] = "primary_key"
        contract["exposes"].append(fines)
        build = _ingest("fines", "debezium", server={"sink": {"type": "iceberg"}})
        build["properties"]["debezium"]["deployment"] = {"mode": "embedded"}
        build["properties"]["sink"] = {"format": "iceberg"}
        build["outputs"] = ["fines"]
        contract["builds"] = [build]
    return contract


@pytest.mark.parametrize("command", ["serve", "doctor"])
@pytest.mark.parametrize(
    ("kind", "refusal"),
    [
        ("a bucket written as an address", "bucket_is_an_address"),
        ("a data profile bound as a table", "data_profile_binding_refused"),
        ("an image signature", "image_signature"),
        ("one connector name for two builds", "same Kafka Connect cluster"),
        ("one id for two builds", "already used by"),
        ("a sink that does not say what it does with changes", "sink_changes_refused"),
    ],
)
def test_what_stops_a_build_or_an_apply_is_served(
    serve: Any, path: Path, capsys: Any, kind: str, refusal: str, command: str
) -> None:
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

    contract = _served_before(kind)
    with pytest.raises(CLIError) as refused:
        _gate_contract_for_plan_or_apply(contract, logging.getLogger("test"), command="plan")
    said = refused.value.context.get("errors") or [refused.value.event]
    assert len(said) == 1 and refusal in said[0], said

    served = contract["exposes"][0]["exposeId"]
    if command == "serve":
        code, said, started = serve(contract, expose_id=served)
        assert code == 0, said
        assert len(started) == 1
        return
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    capsys.readouterr()
    main(["mcp", "output-port", "doctor", str(path), "--expose-id", served, "--json"])
    checks = {check["name"]: check for check in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["contract_valid"]["status"] == "ok", checks["contract_valid"]


def test_an_expose_id_used_twice_is_refused(serve: Any) -> None:
    """The port finds what it serves, and the policy it serves it under, by that id."""
    contract = _contract()
    contract["exposes"].append(_contract()["exposes"][0])
    code, said, started = serve(contract, expose_id="loans")
    assert code == 1 and not started
    assert "'loans' is already used by" in said


def _doctor(path: Path, capsys: Any, *, as_json: bool) -> Any:
    args = SimpleNamespace(
        contract=str(path), env=None, expose_id=None, readable_paths=None, json=as_json
    )
    code = mcp_output_port._run_doctor(args, logging.getLogger("test"))
    return code, capsys.readouterr().out


def test_doctor_names_the_check(path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path.write_text(yaml.safe_dump(_contract()), encoding="utf-8")
    code, said = _doctor(path, capsys, as_json=True)
    checks = {check["name"]: check for check in json.loads(said)["checks"]}
    assert code == 0 and checks["contract_valid"]["status"] == "ok"

    path.write_text(yaml.safe_dump(_without_name()), encoding="utf-8")
    code, said = _doctor(path, capsys, as_json=True)
    report = json.loads(said)
    checks = {check["name"]: check for check in report["checks"]}
    assert code == 1 and report["status"] == "fail"
    assert "'name' is a required" in checks["contract_valid"]["detail"]
    # The other checks still answer.
    assert checks["driver_load"]["status"] == checks["engine_health"]["status"] == "ok"

    code, said = _doctor(path, capsys, as_json=False)
    assert code == 1 and "does not pass the schema check" in said and "fluid validate" in said


@pytest.mark.parametrize("binding", ["loans.csv", {"platform": "local", "location": "loans.csv"}])
def test_doctor_answers_for_a_binding_of_another_shape(
    path: Path, capsys: pytest.CaptureFixture[str], binding: Any
) -> None:
    path.write_text(yaml.safe_dump(_contract(binding=binding)), encoding="utf-8")
    code, said = _doctor(path, capsys, as_json=True)
    checks = {check["name"]: check["status"] for check in json.loads(said)["checks"]}
    assert code == 1 and checks == {"contract_valid": "fail", "driver_load": "fail"}


def test_list_only_shows(path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path.write_text(yaml.safe_dump(_without_name()), encoding="utf-8")
    args = SimpleNamespace(contract=str(path), env=None, json=True)
    assert mcp_output_port._run_list(args, logging.getLogger("test")) == 0
    assert "loans" in capsys.readouterr().out
