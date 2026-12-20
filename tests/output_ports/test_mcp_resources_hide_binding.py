# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``contract.yaml`` and ``expose.json`` resources follow the rule the ``describe`` tool does.

A model reads a contract or an expose through three surfaces: ``describe``, ``resources/read`` of
``contract.yaml`` and ``resources/read`` of ``expose.json``. All three show a binding as
``platform``, ``format`` and ``tableReference`` only. The resources also show ``<omitted>`` under a
credential-named key and mask a string that holds a registered secret, a ``key=value`` secret or a
URL password.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import json
import logging
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.output_ports.mcp._handlers import tool_describe
from fluid_build.output_ports.mcp.policy import OutputPortPolicy
from fluid_build.output_ports.mcp.server import (
    OutputPortMcpServer,
    _binding_summary,
    _model_facing,
    _read_resource_payload,
)

from ._fixtures import make_contract, make_expose

pytestmark = pytest.mark.usefixtures("in_a_scratch_directory")

BASE = "forge://output-port/customer_profiles"
URIS = (f"{BASE}/contract.yaml", f"{BASE}/expose.json")

HELD = "COL_Zq9vLx2mWp_held_value"  # pragma: allowlist secret
URL_PASSWORD = "Hunter2value9"  # pragma: allowlist secret
KEYED_VALUE = "Kv8mQ3xLw7pZ"  # pragma: allowlist secret
CREDENTIAL_VALUE = "cred-user-4821"  # pragma: allowlist secret
CONNECTION_VALUE = "host=db.example.net dbname=sales"
LOCATION_PATH = "/srv/private-share/customers.csv"
LOCATION_HOST = "warehouse.internal.example.net"
FORBIDDEN = (
    HELD,
    URL_PASSWORD,
    KEYED_VALUE,
    CREDENTIAL_VALUE,
    CONNECTION_VALUE,
    LOCATION_PATH,
    LOCATION_HOST,
)


@pytest.fixture()
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _sensitive_expose() -> Dict[str, Any]:
    expose = make_expose(
        columns=[
            {"name": "customer_id", "type": "STRING", "required": True},
            {"name": "email", "type": "STRING", "description": f"held value {HELD}"},
        ],
        semantics={"name": "customer_profiles", "measures": [], "dimensions": []},
        binding={
            "platform": "postgres",
            "format": "postgres_table",
            "location": {
                "path": LOCATION_PATH,
                "table": "customer_profiles",
                "host": LOCATION_HOST,
                "connectionString": f"postgres://app:{URL_PASSWORD}@{LOCATION_HOST}/sales",
            },
            "credentials": {"user": CREDENTIAL_VALUE, "password": CREDENTIAL_VALUE},
        },
    )
    expose["title"] = "Customer profiles"
    expose["version"] = "1.2.0"
    expose["description"] = f"Loaded with api_key={KEYED_VALUE} each night."
    expose["connection"] = CONNECTION_VALUE
    expose["policy"] = {
        "agentPolicy": {"allowedModels": ["model-a"]},
        "authz": {"readers": ["group:readers@example.net"]},
    }
    return expose


def _contract_for(expose: Dict[str, Any]) -> Dict[str, Any]:
    contract = make_contract(exposes=[expose])
    contract["settings"] = {"token": {"value": CREDENTIAL_VALUE}}
    return contract


def _server(contract: Dict[str, Any], expose: Dict[str, Any]) -> OutputPortMcpServer:
    return OutputPortMcpServer(
        contract=contract,
        expose=expose,
        policy=OutputPortPolicy.from_contract_and_flags(expose=expose),
        logger=logging.getLogger("test.resources_hide_binding"),
    )


def _served(contract: Dict[str, Any], expose: Dict[str, Any]) -> Dict[str, str]:
    return {uri: _read_resource_payload(uri=uri, contract=contract, expose=expose) for uri in URIS}


def _parsed(uri: str, text: str) -> Any:
    return yaml.safe_load(text) if uri.endswith(".yaml") else json.loads(text)


def _served_expose(uri: str, text: str) -> Dict[str, Any]:
    document = _parsed(uri, text)
    return document["exposes"][0] if uri.endswith(".yaml") else document


def _values(node: Any) -> List[Any]:
    if isinstance(node, dict):
        return [v for item in node.values() for v in [item, *_values(item)]]
    if isinstance(node, list):
        return [v for item in node for v in [item, *_values(item)]]
    return []


def test_no_secret_or_location_text_is_served(held):
    expose = _sensitive_expose()
    for uri, text in _served(_contract_for(expose), expose).items():
        dumped = yaml.safe_dump(_parsed(uri, text))
        for forbidden in FORBIDDEN:
            assert forbidden not in text, (uri, forbidden)
            assert forbidden not in dumped, (uri, forbidden)


def test_binding_is_the_describe_summary(held):
    expose = _sensitive_expose()
    for uri, text in _served(_contract_for(expose), expose).items():
        assert _served_expose(uri, text)["binding"] == {
            "platform": "postgres",
            "format": "postgres_table",
            "tableReference": "customer_profiles",
        }, uri


def test_credential_named_keys_read_omitted(held):
    expose = _sensitive_expose()
    served = _served(_contract_for(expose), expose)
    for uri, text in served.items():
        shown = _served_expose(uri, text)
        assert shown["connection"] == "<omitted>", uri
    contract_doc = _parsed(URIS[0], served[URIS[0]])
    assert contract_doc["settings"]["token"] == "<omitted>"


def test_the_rest_of_the_expose_is_unchanged(held):
    expose = _sensitive_expose()
    for uri, text in _served(_contract_for(expose), expose).items():
        shown = _served_expose(uri, text)
        assert shown["exposeId"] == "customer_profiles"
        assert shown["kind"] == "table"
        assert shown["title"] == "Customer profiles"
        assert shown["version"] == "1.2.0"
        assert [c["name"] for c in shown["contract"]["schema"]] == ["customer_id", "email"]
        assert shown["semantics"] == {"name": "customer_profiles", "measures": [], "dimensions": []}
        assert shown["policy"]["agentPolicy"] == {"allowedModels": ["model-a"]}
        assert "authz" not in shown["policy"]


def test_a_clean_contract_is_served_but_for_the_binding_location():
    expose = make_expose(
        semantics={"name": "customer_profiles", "measures": [], "dimensions": []},
        binding={
            "platform": "local",
            "format": "csv",
            "location": {"path": "data/customers.csv", "table": "customer_profiles"},
        },
    )
    contract = make_contract(exposes=[expose])
    golden_expose = copy.deepcopy(expose)
    golden_expose["binding"] = {
        "platform": "local",
        "format": "csv",
        "tableReference": "customer_profiles",
    }
    golden_contract = copy.deepcopy(contract)
    golden_contract["exposes"] = [golden_expose]
    served = _served(contract, expose)
    assert served[URIS[0]] == yaml.safe_dump(golden_contract, sort_keys=False)
    assert served[URIS[1]] == json.dumps(golden_expose, indent=2, default=str)


def test_a_file_path_is_absent_from_a_clean_contract():
    expose = make_expose(
        binding={
            "platform": "local",
            "format": "csv",
            "location": {"path": "data/customers.csv", "table": "customer_profiles"},
        },
    )
    for uri, text in _served(make_contract(exposes=[expose]), expose).items():
        assert "data/customers.csv" not in text, uri


def test_resources_and_describe_share_one_binding_rule(held):
    from types import SimpleNamespace

    expose = _sensitive_expose()
    descriptor = SimpleNamespace(
        platform="postgres",
        format="postgres_table",
        table_reference="customer_profiles",
        dialect="postgres",
        capabilities={},
    )
    state = SimpleNamespace(
        expose=expose, get_driver=lambda: SimpleNamespace(descriptor=lambda: descriptor)
    )
    described = tool_describe(state)["binding"]
    location_values = set(expose["binding"]["location"].values()) - {"customer_profiles"}
    for uri, text in _served(_contract_for(expose), expose).items():
        shown = _served_expose(uri, text)
        assert set(shown["binding"]) <= set(described), uri
        assert not any(
            value in location_values
            for value in _values(_parsed(uri, text))
            if isinstance(value, str)
        ), uri


@pytest.mark.parametrize("uri", URIS)
def test_a_file_binding_reads_as_describe_does_over_a_real_driver(uri, tmp_path):
    from ._fixtures import csv_session_factory

    expose = make_expose(semantics={"name": "customers", "measures": [], "dimensions": []})
    state = csv_session_factory(tmp_path, ["customer_id", "email"], [[1, "a@example.net"]])(expose)
    described = tool_describe(state)["binding"]
    contract = make_contract(exposes=[state.expose])

    text = _read_resource_payload(uri=uri, contract=contract, expose=state.expose)

    shown = _served_expose(uri, text)["binding"]
    assert shown == {
        "platform": described["platform"],
        "format": described["format"],
        "tableReference": described["tableReference"],
    }
    assert shown["tableReference"] == "customers"
    assert str(tmp_path) not in text


def test_resources_read_through_an_mcp_client(held):
    from fluid_build._mcp_compat import open_inmemory_session

    expose = _sensitive_expose()
    contract = _contract_for(expose)
    server = _server(contract, expose)

    async def scenario():
        async with open_inmemory_session(server.server) as session:
            listed = await session.list_resources()
            uris = [str(resource.uri) for resource in listed.resources]
            texts = {}
            for uri in URIS:
                read = await session.read_resource(uri)
                texts[uri] = read.contents[0].text
            return uris, texts

    uris, texts = asyncio.run(scenario())
    assert set(URIS) <= set(uris)
    for uri, text in texts.items():
        for forbidden in FORBIDDEN:
            assert forbidden not in text, (uri, forbidden)
        assert set(_served_expose(uri, text)["binding"]) == {
            "platform",
            "format",
            "tableReference",
        }


SPELLINGS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "accessToken",
    "access_token",
    "refresh_token",
    "api_key",
    "apiKey",
    "x-api-key",
    "client_secret",
    "clientSecret",
    "secret_key",
    "private_key",
    "passphrase",
    "sasl.password",
    "AWS_SECRET_ACCESS_KEY",
)


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("uri", URIS)
def test_a_credential_key_in_any_spelling_reads_omitted(uri, spelling):
    expose = _sensitive_expose()
    expose["settings"] = {spelling: CREDENTIAL_VALUE, "nested": [{spelling: CREDENTIAL_VALUE}]}
    contract = _contract_for(expose)

    text = _read_resource_payload(uri=uri, contract=contract, expose=expose)

    assert CREDENTIAL_VALUE not in text
    served = _served_expose(uri, text)
    assert served["settings"][spelling] == "<omitted>"
    assert served["settings"]["nested"][0][spelling] == "<omitted>"


@pytest.mark.parametrize("value", [12345678, 3.5, ["a", "b"], {"user": "svc"}])
def test_a_number_a_list_and_a_mapping_under_a_credential_key_read_omitted(value):
    expose = _sensitive_expose()
    expose["settings"] = {"password": value}

    served = _served_expose(
        URIS[1], _read_resource_payload(uri=URIS[1], contract=_contract_for(expose), expose=expose)
    )

    assert served["settings"]["password"] == "<omitted>"


@pytest.mark.parametrize("value", [True, False, None, ""])
def test_a_flag_a_null_and_an_empty_string_under_a_credential_key_are_kept(value):
    expose = _sensitive_expose()
    expose["settings"] = {"token": value}

    served = _served_expose(
        URIS[1], _read_resource_payload(uri=URIS[1], contract=_contract_for(expose), expose=expose)
    )

    assert served["settings"]["token"] == value


@pytest.mark.parametrize(
    "key", ["token_type", "secret_name", "token_id", "authKind", "credential_store", "token_url"]
)
def test_a_key_that_names_a_thing_keeps_its_value(key):
    expose = _sensitive_expose()
    expose["settings"] = {key: "keychain"}

    served = _served_expose(
        URIS[1], _read_resource_payload(uri=URIS[1], contract=_contract_for(expose), expose=expose)
    )

    assert served["settings"][key] == "keychain"


@pytest.mark.parametrize("uri", URIS)
def test_a_token_budget_and_an_auth_mode_keep_their_values(uri):
    expose = _sensitive_expose()
    expose["policy"]["agentPolicy"].update({"maxTokensPerDay": 50000, "maxTokensPerRequest": 4096})
    expose["mcp"] = {
        "auth": {"mode": "oidc", "issuer": "https://idp.example.net", "audience": "mcp"}
    }
    expose["settings"] = {"token_count": 7, "tokenBudget": 9, "max_tokens": 11, "tokens": 13}

    served = _served_expose(
        uri, _read_resource_payload(uri=uri, contract=_contract_for(expose), expose=expose)
    )

    assert served["policy"]["agentPolicy"]["maxTokensPerDay"] == 50000
    assert served["policy"]["agentPolicy"]["maxTokensPerRequest"] == 4096
    assert served["mcp"]["auth"] == {
        "mode": "oidc",
        "issuer": "https://idp.example.net",
        "audience": "mcp",
    }
    assert served["settings"] == {
        "token_count": 7,
        "tokenBudget": 9,
        "max_tokens": 11,
        "tokens": 13,
    }


@pytest.mark.parametrize("uri", URIS)
def test_a_credential_inside_an_auth_block_is_still_omitted(uri):
    expose = _sensitive_expose()
    expose["mcp"] = {"auth": {"mode": "static", "client_secret": CREDENTIAL_VALUE}}

    text = _read_resource_payload(uri=uri, contract=_contract_for(expose), expose=expose)

    assert CREDENTIAL_VALUE not in text
    served = _served_expose(uri, text)
    assert served["mcp"]["auth"] == {"mode": "static", "client_secret": "<omitted>"}


def test_an_older_binding_shows_its_provider_as_the_platform():
    expose = _sensitive_expose()
    expose["binding"] = {
        "provider": "gcp",
        "location": {"table": "transactions", "path": LOCATION_PATH},
    }

    served = _served_expose(
        URIS[1], _read_resource_payload(uri=URIS[1], contract=_contract_for(expose), expose=expose)
    )

    assert served["binding"]["platform"] == "gcp"
    assert LOCATION_PATH not in json.dumps(served)


FILE_LOCATIONS = [
    ("csv", {"path": "/srv/private-share/customers.csv", "table": "customers"}),
    ("parquet", {"path": "data/customers.parquet", "table": "customers"}),
    ("json", {"path": "C:\\data\\customers.json", "table": "customers"}),
    (
        "csv",
        {
            "path": "s3://bucket/key.csv?X-Amz-Signature=abc123sig&X-Amz-Expires=60",
            "table": "customers",
        },
    ),
    (
        "csv",
        {
            "path": "https://svc:pw9@files.example.net/c.csv",  # pragma: allowlist secret
            "table": "customers",
        },
    ),
]
PATH_FRAGMENTS = ("private-share", "customers.parquet", "customers.json", "X-Amz", "files.example")


@pytest.mark.parametrize("uri", URIS)
@pytest.mark.parametrize("fmt, location", FILE_LOCATIONS)
def test_a_file_binding_shows_its_table_name_and_no_path_text(uri, fmt, location):
    expose = _sensitive_expose()
    expose["binding"] = {"platform": "local", "format": fmt, "location": location}

    text = _read_resource_payload(uri=uri, contract=_contract_for(expose), expose=expose)

    for fragment in PATH_FRAGMENTS:
        assert fragment not in text, fragment
    assert "s3://" not in text and "pw9" not in text
    assert _served_expose(uri, text)["binding"] == {
        "platform": "local",
        "format": fmt,
        "tableReference": "customers",
    }


def test_a_file_binding_without_a_table_shows_none():
    expose = _sensitive_expose()
    expose["binding"] = {
        "platform": "local",
        "format": "csv",
        "location": {"path": "/srv/private-share/customers.csv"},
    }

    shown = _served_expose(
        URIS[1], _read_resource_payload(uri=URIS[1], contract=_contract_for(expose), expose=expose)
    )

    assert shown["binding"]["tableReference"] is None


def test_a_warehouse_reference_stays_as_it_is():
    expose = _sensitive_expose()
    expose["binding"] = {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "p1", "dataset": "d1", "table": "t1"},
    }

    shown = _served_expose(
        URIS[1], _read_resource_payload(uri=URIS[1], contract=_contract_for(expose), expose=expose)
    )

    assert shown["binding"]["tableReference"] == "p1.d1.t1"


def _described(expose: Dict[str, Any]) -> Dict[str, Any]:
    from types import SimpleNamespace

    descriptor = SimpleNamespace(
        platform="postgres",
        format="postgres_table",
        table_reference="customer_profiles",
        dialect="postgres",
        capabilities={},
    )
    state = SimpleNamespace(
        expose=expose, get_driver=lambda: SimpleNamespace(descriptor=lambda: descriptor)
    )
    return tool_describe(state)


def test_describe_returns_no_credential_text(held):
    expose = _sensitive_expose()
    expose["contract"]["schema"][1]["description"] = f"held value {HELD}"
    expose["semantics"] = {"name": "x", "note": f"password={KEYED_VALUE}"}
    expose["policy"]["agentPolicy"]["credentials"] = {"password": CREDENTIAL_VALUE}
    expose["title"] = f"Profiles {HELD} password={KEYED_VALUE}"

    described = _described(expose)

    text = json.dumps(described)
    for forbidden in (HELD, KEYED_VALUE, CREDENTIAL_VALUE):
        assert forbidden not in text, forbidden
    assert described["agentPolicy"]["credentials"] == "<omitted>"


def test_describe_keeps_a_clean_contract_as_it_was():
    expose = make_expose(semantics={"name": "customer_profiles", "measures": [], "dimensions": []})
    expose["title"] = "Customer profiles"
    expose["version"] = "1.2.0"
    expose["policy"] = {"agentPolicy": {"maxTokensPerDay": 50000, "allowedModels": ["model-a"]}}

    described = _described(expose)

    assert described["exposeId"] == "customer_profiles"
    assert described["title"] == "Customer profiles"
    assert described["kind"] == "table"
    assert described["version"] == "1.2.0"
    assert described["contract"] == expose["contract"]
    assert described["semantics"] == expose["semantics"]
    assert described["agentPolicy"] == {"maxTokensPerDay": 50000, "allowedModels": ["model-a"]}
    assert described["binding"]["tableReference"] == "customer_profiles"


@pytest.mark.parametrize(
    "value", [b"secret-bytes", {"a", "b"}, datetime.date(2026, 1, 2), datetime.timedelta(1)]
)
def test_a_value_of_another_type_under_a_credential_key_is_omitted(value):
    assert _model_facing({"password": value, "connection": value}) == {
        "password": "<omitted>",
        "connection": "<omitted>",
    }


def test_the_binding_key_is_compared_without_case_or_blanks():
    binding = {"platform": "x", "format": "csv", "location": {"path": "/a/b.csv", "table": "t"}}

    shown = _model_facing({"Binding ": binding, "bindings": [binding]})

    summary = {"platform": "x", "format": "csv", "tableReference": "t"}
    assert shown == {"Binding ": summary, "bindings": [summary]}


@pytest.mark.parametrize(
    "key", ["connectionUrl", "connection_url", "jdbcUrl", "jdbc_url", "conn", " DSN "]
)
def test_more_connection_keys_read_omitted(key):
    assert _model_facing({key: "host=db.example.net"}) == {key: "<omitted>"}


def test_a_platform_or_format_that_is_not_text_reads_none():
    summary = _binding_summary(
        {"platform": {"a": 1}, "format": ["csv"], "location": {"table": "t"}}
    )

    assert summary == {"platform": None, "format": None, "tableReference": "t"}


def test_the_contract_resource_description_names_what_is_served():
    from fluid_build.output_ports.mcp.server import _render_resources

    expose = _sensitive_expose()
    resources = _render_resources(contract=_contract_for(expose), expose=expose, contract_path=None)

    text = next(r.description for r in resources if str(r.uri).endswith("contract.yaml"))
    assert "summarised" in text and "omitted" in text
    assert "full" not in text
