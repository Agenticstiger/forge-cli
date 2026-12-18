# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid publish --dry-run`` lists the requests a publish sends, and sends none.

For the Data Mesh Manager, DataHub and OpenMetadata targets the dry run used to
answer ``{"dry_run": true, "valid": true}`` and nothing else. Each registrar now
plans its publish by running the publish code against a recorder, so the dry run
prints every request (method, path, query, masked headers, body) in order, and a
publish sends exactly those requests. Pinned here:

* the dry run opens no socket and resolves no host name;
* for each registrar, the plan equals the requests a push sends to a fake catalog
  that holds nothing yet;
* a value a request takes from an earlier response shows as ``<id from step N>``;
* the key never appears, and a publish that would refuse fails the dry run.
"""

from __future__ import annotations

import json
import logging
import socket
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
import respx
import yaml

from tests._infrastructure.recorded_requests import assert_same_requests, record_push

pytestmark = pytest.mark.unit

_KEY = "library-key-not-a-secret"  # pragma: allowlist secret

_CLEARED = (
    "DMM_API_URL",
    "DMM_API_KEY",
    "FLUID_CATALOG_DMM_URL",
    "FLUID_CATALOG_DMM_TOKEN",
    "FLUID_CATALOG_DATAHUB_URL",
    "DATAHUB_GMS_URL",
    "DATAHUB_GMS_HOST",
    "DATAHUB_SERVER",
    "FLUID_CATALOG_DATAHUB_TOKEN",
    "DATAHUB_GMS_TOKEN",
    "FLUID_CATALOG_OPENMETADATA_URL",
    "OPENMETADATA_SERVER_URL",
    "OPENMETADATA_HOST",
    "FLUID_CATALOG_OPENMETADATA_TOKEN",
    "OPENMETADATA_JWT_TOKEN",
    "DMM_AUTO_APPROVE_ACCESS",
    "FLUID_SECRETS_FILE",
)


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "gold.library.loans",
        "name": "Library loans",
        "description": "Books out on loan, per branch",
        "domain": "library",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "circulation", "email": "desk@library.example"},
        },
        "consumes": [{"productId": "silver.library.catalogue", "exposeId": "titles"}],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "string", "required": True},
                        {"name": "_loaded_at", "type": "timestamp"},
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": "loans_fresh",
                                "type": "freshness",
                                "selector": "_loaded_at",
                                "window": "PT26H",
                                "operator": "<=",
                            }
                        ]
                    },
                },
            }
        ],
    }


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in _CLEARED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def contract_file(tmp_path: Path) -> Path:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(), sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Every way out of the process raises, and is recorded if it was tried."""
    tried: List[str] = []

    def refuse(name: str):
        def _refused(*args: Any, **kwargs: Any) -> Any:
            tried.append(name)
            raise AssertionError(f"the dry run tried the network: {name}{args[:1]}")

        return _refused

    monkeypatch.setattr(socket.socket, "connect", refuse("socket.connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("socket.connect_ex"))
    monkeypatch.setattr(socket, "create_connection", refuse("socket.create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("socket.getaddrinfo"))
    return tried


def _publish(*argv: str) -> int:
    from fluid_build.cli import build_parser

    args = build_parser().parse_args(["publish", *argv, "--format", "json"])
    return args.func(args, logging.getLogger("test.publish"))


_TARGETS = {
    "datamesh_manager": {"DMM_API_URL": "https://catalog.library.example", "DMM_API_KEY": _KEY},
    "datahub": {
        "FLUID_CATALOG_DATAHUB_URL": "https://datahub.library.example",
        "FLUID_CATALOG_DATAHUB_TOKEN": _KEY,
    },
    "openmetadata": {
        "FLUID_CATALOG_OPENMETADATA_URL": "https://openmetadata.library.example",
        "FLUID_CATALOG_OPENMETADATA_TOKEN": _KEY,
    },
}

_EXPECTED_WRITES = {
    "datamesh_manager": [
        ("PUT", "/api/teams/circulation"),
        ("PUT", "/api/datacontracts/gold.library.loans.loans"),
        ("PUT", "/api/dataproducts/gold.library.loans"),
        ("PUT", "/api/access/gold.library.loans__uses__silver.library.catalogue__titles"),
    ],
    "openmetadata": [
        ("PUT", "/api/v1/tables"),
        ("PUT", "/api/v1/dataContracts/odcs/yaml"),
    ],
}


@pytest.mark.parametrize("target", sorted(_TARGETS))
def test_the_dry_run_lists_every_request_and_opens_no_socket(
    target: str,
    contract_file: Path,
    no_network: List[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in _TARGETS[target].items():
        monkeypatch.setenv(name, value)

    code = _publish(str(contract_file), "--target", target, "--dry-run")
    out = capsys.readouterr().out

    assert code == 0, out
    assert no_network == []
    [result] = json.loads(out)
    details = result["details"]
    # The keys the dry run printed before stay; the plan only adds keys.
    assert details["dry_run"] is True and details["valid"] is True
    for key in ("endpoint", "headers", "requests", "lineage", "summary", "assumes"):
        assert key in details, key
    assert details["requests"], "the dry run listed no requests"
    assert [r["step"] for r in details["requests"]] == list(range(1, len(details["requests"]) + 1))
    writes = [(r["method"], r["path"]) for r in details["requests"] if r["kind"] == "write"]
    if target in _EXPECTED_WRITES:
        assert writes == _EXPECTED_WRITES[target]
    else:
        assert writes and all(method == "POST" for method, _ in writes)
    assert details["lineage"]["edges"] == [
        {
            "from_product_id": "silver.library.catalogue",
            "from_expose_id": "titles",
            "to_product_id": "gold.library.loans",
            "to_expose_id": "loans",
        }
    ]
    assert _KEY not in out


def test_the_dmm_plan_sends_the_freshness_rule_as_entropy_reads_it(
    contract_file: Path,
    no_network: List[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in _TARGETS["datamesh_manager"].items():
        monkeypatch.setenv(name, value)

    assert _publish(str(contract_file), "--target", "datamesh_manager", "--dry-run") == 0
    [result] = json.loads(capsys.readouterr().out)

    [contract_put] = [
        r
        for r in result["details"]["requests"]
        if r["method"] == "PUT" and r["path"].startswith("/api/datacontracts/")
    ]
    text = json.dumps(contract_put["body"])
    assert '"implementation": "{' in text, text


def test_an_openmetadata_contract_import_names_the_read_it_takes_the_table_id_from(
    contract_file: Path,
    no_network: List[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in _TARGETS["openmetadata"].items():
        monkeypatch.setenv(name, value)

    assert _publish(str(contract_file), "--target", "openmetadata", "--dry-run") == 0
    requests = json.loads(capsys.readouterr().out)[0]["details"]["requests"]

    [lookup] = [r for r in requests if r["method"] == "GET"]
    [contract_import] = [r for r in requests if r["path"] == "/api/v1/dataContracts/odcs/yaml"]
    assert contract_import["params"]["entityId"] == f"<id from step {lookup['step']}>"
    assert contract_import["takes_from_steps"] == [lookup["step"]]
    assert contract_import["headers"]["Content-Type"] == "application/yaml"
    assert "apiVersion" in contract_import["body"]


def test_a_publish_that_would_refuse_fails_the_dry_run_with_its_reason(
    contract_file: Path,
    no_network: List[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The key may not go over plain http to a host that is not local; nor may a plan."""
    monkeypatch.setenv("DMM_API_URL", "http://catalog.library.example")
    monkeypatch.setenv("DMM_API_KEY", _KEY)

    code = _publish(str(contract_file), "--target", "datamesh_manager", "--dry-run")
    [result] = json.loads(capsys.readouterr().out)

    assert code != 0
    assert result["success"] is False
    assert result["error"].startswith("A publish would refuse: ")
    assert "http" in result["error"]
    assert "requests" not in result["details"]
    assert no_network == []


def test_a_dmm_dry_run_without_a_key_still_plans_and_says_a_publish_would_refuse(
    contract_file: Path,
    no_network: List[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DMM_API_URL", "https://catalog.library.example")

    assert _publish(str(contract_file), "--target", "datamesh_manager", "--dry-run") == 0
    details = json.loads(capsys.readouterr().out)[0]["details"]

    assert details["requests"]
    assert any("DMM_API_KEY" in note for note in details["notes"])


def test_a_datahub_plan_says_what_it_assumes_about_structured_properties(
    contract_file: Path,
    no_network: List[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in _TARGETS["datahub"].items():
        monkeypatch.setenv(name, value)

    assert _publish(str(contract_file), "--target", "datahub", "--dry-run") == 0
    details = json.loads(capsys.readouterr().out)[0]["details"]

    assert any("structured properties" in note for note in details["notes"])


# ── The plan is what a push sends ────────────────────────────────────────


@pytest.fixture
def recorded_push(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Every request a push sends, recorded as it leaves the guarded client."""
    return record_push(monkeypatch)


def _payload() -> Any:
    from fluid_build.api.catalog_publication import CatalogPublicationPayload

    return CatalogPublicationPayload.from_contract(_contract(), {})


def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setattr(time, "time", lambda: 1_766_000_000.0)


@respx.mock
def test_the_dmm_plan_is_what_a_push_sends(
    recorded_push: List[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners.catalog_registrars.datamesh_manager import (
        DataMeshManagerRegistrar,
    )

    respx.get("https://catalog.library.example/api/dataproducts").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get("https://catalog.library.example/api/access").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    respx.route(method="PUT").mock(return_value=httpx.Response(200, json={}))
    respx.route(method="POST").mock(return_value=httpx.Response(200, json={}))
    registrar = DataMeshManagerRegistrar(
        api_url="https://catalog.library.example", api_token=_KEY, auto_approve_access=True
    )

    planned = registrar.plan(_payload())
    assert recorded_push == [], "planning sent a request"
    result = registrar.register_payload(_payload())

    assert result.succeeded, result.error
    assert_same_requests(planned, recorded_push)
    assert (
        "POST",
        "/api/access/gold.library.loans__uses__silver.library.catalogue__titles/approve",
    ) in [(r.method, r.path) for r in planned]


def test_the_datahub_plan_is_what_a_push_sends(
    datahub_mock: Any, recorded_push: List[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners.catalog_registrars.datahub import DataHubRegistrar

    _fixed_clock(monkeypatch)
    registrar = DataHubRegistrar(base_url="https://datahub.test", api_token=_KEY)

    planned = registrar.plan(_payload())
    assert recorded_push == [], "planning sent a request"
    result = registrar.register_payload(_payload())

    assert result.succeeded, result.error
    assert_same_requests(planned, recorded_push)


def test_the_openmetadata_plan_is_what_a_push_sends(
    openmetadata_mock: Any, recorded_push: List[Any]
) -> None:
    from fluid_build.build_runners.catalog_registrars.openmetadata import (
        OpenMetadataRegistrar,
    )

    registrar = OpenMetadataRegistrar(base_url="https://openmetadata.test", api_token=_KEY)

    planned = registrar.plan(_payload())
    assert recorded_push == [], "planning sent a request"
    result = registrar.register_payload(_payload())

    assert result.succeeded, result.error
    assert_same_requests(planned, recorded_push)
    assert openmetadata_mock.odcs_contracts, "the push imported no contract"


def test_planning_leaves_the_registrar_as_it_was() -> None:
    from fluid_build.build_runners.catalog_registrars.datahub import DataHubRegistrar

    registrar = DataHubRegistrar(base_url="https://datahub.test")
    registrar.plan(_payload())

    assert registrar._recorder is None
    assert registrar._structured_properties_supported is None
