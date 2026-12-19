# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a published ODCS server copies from a binding is held to what the rest of the export is.

``servers[]`` and a schema object's ``physicalName`` are read from ``binding.location``, which
holds whatever the operator's environment resolves into it: an endpoint URL with the password
in it, a path that names a credential variable. Neither belongs in a document made to be
published, so a URL loses its ``user:password@`` and a value that holds a credential is not
written at all (the required field then takes its deploy-time placeholder).
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict

import pytest

from fluid_build.providers.odcs import OdcsProvider

pytestmark = pytest.mark.unit

PASSWORD = "lib-pw-0004"  # pragma: allowlist secret


def _contract(platform: str, location: Dict[str, Any], **binding: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "sample.loans_v1",
        "name": "Sample Loans",
        "description": "Loans of a sample library.",
        "domain": "Lending",
        "metadata": {"productType": "ADP", "owner": {"team": "library-team"}},
        "exposes": [
            {
                "exposeId": "archive",
                "version": "1.0.0",
                "kind": "table",
                "binding": {"platform": platform, "location": location, **binding},
                "contract": {"schema": [{"name": "loan_id", "type": "STRING", "required": True}]},
            }
        ],
    }


def _render(contract: Dict[str, Any], version: str = "3.1.0") -> Dict[str, Any]:
    return OdcsProvider().render(copy.deepcopy(contract), version=version, expose_id="archive")


def _server(contract: Dict[str, Any], version: str = "3.1.0") -> Dict[str, Any]:
    (server,) = _render(contract, version)["servers"]
    return server


def test_a_url_loses_its_user_and_password() -> None:
    location = {
        "bucket": "lib-archive",
        "endpointUrl": f"http://minio:{PASSWORD}@minio.example:9000",
    }
    contract = _contract("aws", location)
    assert _server(contract)["endpointUrl"] == "http://minio.example:9000"
    assert PASSWORD not in json.dumps(_render(contract))


def test_the_endpoint_of_a_binding_loses_its_user_and_password_too() -> None:
    """``endpointUrl`` sits at the binding's own level in a hand-written contract."""
    contract = _contract(
        "aws",
        {"bucket": "lib-archive"},
        endpointUrl=f"https://minio:{PASSWORD}@minio.example:9000/x",
    )
    assert _server(contract)["endpointUrl"] == "https://minio.example:9000/x"


def test_a_credential_named_placeholder_is_not_written() -> None:
    contract = _contract("aws", {"bucket": "lib-archive", "path": "{{ env.API_TOKEN }}"})
    doc = _render(contract)
    assert doc["servers"][0]["location"] == "s3://lib-archive"
    assert "physicalName" not in doc["schema"][0]
    assert "API_TOKEN" not in json.dumps(doc)


def test_a_secret_placeholder_is_not_written_and_the_required_field_takes_its_placeholder() -> None:
    contract = _contract("postgres", {"host": "{{ secret.pg_host }}", "database": "loans"})
    server = _server(contract)
    assert server["host"] == "${POSTGRES_HOST}"
    assert server["database"] == "loans"


def test_user_and_password_without_a_scheme_are_not_written() -> None:
    contract = _contract("kafka", {"host": f"etl:{PASSWORD}@broker.library.example:9092"})
    doc = _render(contract)
    assert doc["servers"][0]["host"] == "${KAFKA_BOOTSTRAP_SERVERS}"
    assert PASSWORD not in json.dumps(doc)


def test_a_url_with_two_at_signs_is_cut_at_the_last_one() -> None:
    url = f"http://a@b:{PASSWORD}@minio.example:9000/x"
    contract = _contract("aws", {"bucket": "lib-archive", "endpointUrl": url})
    assert _server(contract)["endpointUrl"] == "http://minio.example:9000/x"
    assert PASSWORD not in json.dumps(_render(contract))


@pytest.mark.parametrize(
    "url",
    [
        f"http:///etl:{PASSWORD}@minio.example/x",
        f"http:\\\\etl:{PASSWORD}@minio.example/x",
        f"http:////etl:{PASSWORD}@minio.example/x",
    ],
)
def test_a_url_that_a_parser_reads_with_userinfo_is_not_written(url: str) -> None:
    """Three slashes or a backslash after the scheme: a URL parser still reads ``etl:...`` as the
    user and password, so no part of the URL is written, to a server or anywhere else."""
    doc = _render(_contract("aws", {"bucket": "lib-archive", "endpointUrl": url}))
    assert "endpointUrl" not in doc["servers"][0]
    assert PASSWORD not in json.dumps(doc)


def _render_whole(contract: Dict[str, Any], version: str = "3.1.0") -> Dict[str, Any]:
    """The whole contract in one document, as ``fluid odcs export`` writes it without an expose."""
    return OdcsProvider().render(copy.deepcopy(contract), version=version)


@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
@pytest.mark.parametrize(
    "host",
    [
        f"libreader:{PASSWORD}@db.library.example",
        f"libreader:{PASSWORD}@db.library.example:5432",
        "libreader@db.library.example",
    ],
)
def test_a_host_that_holds_a_user_is_not_written(host: str, version: str) -> None:
    """A bare host is no URL, so the URL cut never read it: the server takes its placeholder,
    and the copy of the binding in ``fluidExtras`` leaves the host out as well."""
    contract = _contract("postgres", {"host": host, "database": "loans"})
    for doc in (_render(contract, version), _render_whole(contract, version)):
        assert doc["servers"][0]["host"] == "${POSTGRES_HOST}"
        assert "libreader" not in json.dumps(doc)


@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
@pytest.mark.parametrize(
    "endpoint",
    [
        f"http:libreader:{PASSWORD}@minio.library.example:9000",
        f"https:/libreader:{PASSWORD}@minio.library.example:9000",
        f"libreader:{PASSWORD}@minio.library.example:9000",
        f"https://minio.library.example:9000/?t%6fken={PASSWORD}",
    ],
)
def test_an_endpoint_a_url_check_could_miss_is_not_written(endpoint: str, version: str) -> None:
    """One slash or none after the scheme, no scheme at all, and a token whose parameter name
    is percent-encoded: a parser reads each as a user, a password or a signed link."""
    contract = _contract("aws", {"bucket": "lib-archive", "endpointUrl": endpoint})
    for doc in (_render(contract, version), _render_whole(contract, version)):
        assert "endpointUrl" not in doc["servers"][0]
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


@pytest.mark.parametrize("field", ["bucket", "path", "table", "dataset", "topic", "prefix"])
def test_a_location_value_that_starts_with_a_user_and_password_is_not_written(field: str) -> None:
    """No place a binding names starts with ``user:password@``: the value is a credential in front
    of a host, in the server, in an object name and in the copy ``fluidExtras`` carries."""
    contract = _contract(
        "aws", {"bucket": "lib-archive", field: f"libreader:{PASSWORD}@files.example"}
    )
    for doc in (_render(contract), _render_whole(contract)):
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
@pytest.mark.parametrize("mark", ["/", "?", "#", "\\"])
def test_a_password_that_holds_a_delimiter_does_not_hide_the_user(mark: str, version: str) -> None:
    host = f"libreader:Zq9{mark}{PASSWORD}@db.library.example"
    contract = _contract("postgres", {"host": host, "database": "loans"})
    for doc in (_render(contract, version), _render_whole(contract, version)):
        assert doc["servers"][0]["host"] == "${POSTGRES_HOST}"
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


@pytest.mark.parametrize("field", ["table", "path", "topic", "stream"])
def test_an_object_name_that_starts_with_a_user_and_password_is_not_written(field: str) -> None:
    value = f"libreader/{PASSWORD}@db.library.example"
    contract = _contract("postgres", {"host": "db.library.example", field: value})
    for doc in (_render(contract), _render_whole(contract)):
        assert "physicalName" not in doc["schema"][0]
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


@pytest.mark.parametrize(
    "endpoint",
    [
        f"postgresql:/libreader:{PASSWORD}@db.library.example/x",
        f"libreader/{PASSWORD}@//db.library.example:1521/ORCL",
    ],
)
def test_a_one_slash_url_or_an_oracle_connect_string_is_not_written(endpoint: str) -> None:
    contract = _contract("aws", {"bucket": "lib-archive", "endpointUrl": endpoint})
    for doc in (_render(contract), _render_whole(contract)):
        assert "endpointUrl" not in doc["servers"][0]
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


def test_an_iceberg_warehouse_that_starts_with_a_user_and_password_is_not_written() -> None:
    contract = _contract(
        "aws",
        {
            "catalog": "rest",
            "uri": "https://catalog.library.example/api",
            "warehouse": f"libreader:Zq9/{PASSWORD}@files.library.example",
            "database": "lending",
        },
        format="iceberg",
    )
    doc = _render(contract, "3.2.0")
    assert "warehouse" not in doc["servers"][0]
    assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


def test_a_password_with_a_space_in_a_url_is_not_written_anywhere() -> None:
    """The server cuts the URL; the copy of the binding in ``fluidExtras`` leaves it out."""
    endpoint = f"https://libreader:Zq9 {PASSWORD}@minio.library.example"
    contract = _contract("aws", {"bucket": "lib-archive", "endpointUrl": endpoint})
    for doc in (_render(contract), _render_whole(contract)):
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


@pytest.mark.parametrize("gap", [" ", "\t"])
def test_a_password_with_white_space_in_the_endpoint_of_a_binding_is_not_written(gap: str) -> None:
    """``endpointUrl`` sits at the binding's own level, beside ``location``: the server cuts it
    and the copy of the binding in ``fluidExtras`` leaves it out."""
    contract = _contract(
        "aws",
        {"bucket": "lib-archive"},
        endpointUrl=f"https://libreader:Zq9{gap}{PASSWORD}@minio.library.example:9000/x",  # pragma: allowlist secret
    )
    for doc in (_render(contract), _render_whole(contract)):
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


def test_a_credential_in_front_of_a_url_in_an_endpoint_is_not_written_anywhere() -> None:
    endpoint = f"libreader:Zq9/{PASSWORD}@db.library.example https://x.library.example"
    contract = _contract("aws", {"bucket": "lib-archive"}, endpointUrl=endpoint)
    for doc in (_render(contract), _render_whole(contract)):
        assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


def test_a_url_with_no_scheme_loses_its_user_and_password() -> None:
    """``//user:password@host`` is cut in the server, and no copy of it stays in ``fluidExtras``."""
    contract = _contract(
        "aws",
        {"bucket": "lib-archive", "endpointUrl": f"//libreader:{PASSWORD}@minio.library.example"},
    )
    doc = _render(contract)
    assert doc["servers"][0]["endpointUrl"] == "//minio.library.example"
    assert PASSWORD not in json.dumps(doc) and "libreader" not in json.dumps(doc)


def test_an_at_sign_in_the_path_of_a_url_is_not_written_to_a_server() -> None:
    """Some parsers read it as the end of the userinfo, so the server leaves the URL out."""
    contract = _contract(
        "aws", {"bucket": "lib-archive", "endpointUrl": f"http://minio.example/x@{PASSWORD}"}
    )
    assert "endpointUrl" not in _server(contract)


def test_configuration_that_names_no_credential_stays() -> None:
    contract = _contract(
        "postgres",
        {
            "host": "db.library.example",
            "port": 5432,
            "database": "{{ env.LIB_DB }}",
            "schema": "public",
        },
    )
    assert _server(contract) == {
        "server": "archive",
        "type": "postgres",
        "host": "db.library.example",
        "port": 5432,
        "database": "{{ env.LIB_DB }}",
        "schema": "public",
    }


def test_a_dependency_is_held_to_the_same_rule() -> None:
    contract = _contract("aws", {"bucket": "lib-archive"})
    contract["expects"] = [
        {
            "id": "members",
            "binding": {
                "platform": "aws",
                "location": {
                    "bucket": "lib-members",
                    "endpointUrl": f"http://minio:{PASSWORD}@minio.example:9000",
                    "path": "{{ env.API_TOKEN }}",
                },
            },
        }
    ]
    doc = OdcsProvider().render(copy.deepcopy(contract))
    text = json.dumps(doc)
    assert PASSWORD not in text and "API_TOKEN" not in text
    members = next(s for s in doc["servers"] if s["server"] == "members")
    assert members["endpointUrl"] == "http://minio.example:9000"


def test_an_iceberg_server_is_held_to_the_same_rule() -> None:
    contract = _contract(
        "aws",
        {
            "catalog": "rest",
            "uri": f"https://etl:{PASSWORD}@catalog.library.example/api",
            "warehouse": "{{ env.API_TOKEN }}",
            "database": "lending",
        },
        format="iceberg",
    )
    server = _server(contract, "3.2.0")
    assert server["type"] == "iceberg"
    assert server["catalogUrl"] == "https://catalog.library.example/api"
    assert "warehouse" not in server
    assert PASSWORD not in json.dumps(server) and "API_TOKEN" not in json.dumps(server)


@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
def test_the_published_server_is_valid_odcs(version: str) -> None:
    contract = _contract(
        "aws",
        {
            "bucket": "lib-archive",
            "path": "{{ env.API_TOKEN }}",
            "endpointUrl": f"http://minio:{PASSWORD}@minio.example:9000",
        },
    )
    OdcsProvider().validate_contract(_render(contract, version))
