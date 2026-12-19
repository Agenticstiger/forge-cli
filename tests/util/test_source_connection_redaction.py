# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A source connection is sent to a catalog without its user and password.

``redact_source_connection`` keeps a short list of fields (host, database, url and the
like) and drops every other. A URL in one of them could still carry the user and password
of the connection in its userinfo, which no word check names, so a URL goes out without it.
"""

from __future__ import annotations

import pytest

from fluid_build.util.contract import builds_to_canonical_input_ports, redact_source_connection

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "written, sent",
    [
        (
            "postgresql://reader:hunter2-library@db.library.example:5432/branch",  # pragma: allowlist secret
            "postgresql://db.library.example:5432/branch",
        ),
        ("postgresql://reader@db.library.example/branch", "postgresql://db.library.example/branch"),
        (
            "https://svc:s3cr3t-garden@api.garden.example/v2",  # pragma: allowlist secret
            "https://api.garden.example/v2",
        ),
        (
            "postgresql://db.library.example:5432/branch",
            "postgresql://db.library.example:5432/branch",
        ),
        ("db.library.example", "db.library.example"),
    ],
)
@pytest.mark.parametrize("field", ["url", "endpoint", "host"])
def test_a_url_goes_out_without_its_user_and_password(field: str, written: str, sent: str) -> None:
    assert redact_source_connection({field: written}) == {field: sent}


def test_a_value_that_names_a_credential_is_still_dropped() -> None:
    kept = redact_source_connection(
        {
            "host": "db.library.example",
            "url": "postgresql://db.library.example/branch?sslpassword=abc",
            "region": "{{ env.LIBRARY_SECRET_REGION }}",
            "user": "reader",
            "password": "{{ env.LIBRARY_DB_PASSWORD }}",
        }
    )

    assert kept == {"host": "db.library.example"}


def test_a_placeholder_is_passed_through_as_written() -> None:
    assert redact_source_connection({"host": "{{ env.LIBRARY_DB_HOST }}"}) == {
        "host": "{{ env.LIBRARY_DB_HOST }}"
    }


def test_the_input_ports_of_a_build_carry_the_url_without_userinfo() -> None:
    contract = {
        "builds": [
            {
                "id": "ingest",
                "properties": {
                    "source": {
                        "kind": "postgres",
                        "mode": "full_refresh",
                        "streams": ["members"],
                        "connection": {
                            "database": "branch",
                            "url": "postgresql://reader:hunter2-library@db.library.example/branch",  # pragma: allowlist secret
                        },
                    }
                },
            }
        ]
    }

    [port] = builds_to_canonical_input_ports(contract)

    assert port["source_connection"] == {
        "database": "branch",
        "url": "postgresql://db.library.example/branch",
    }
    assert "hunter2-library" not in repr(port)


# A marker for a user and password: it holds none of the words a name check looks for, so only
# the shape of the value can say it is a credential.
_ODD = "zz-library-pw-55"  # pragma: allowlist secret


@pytest.mark.parametrize(
    "field, written",
    [
        ("host", f"reader:{_ODD}@db.library.example"),
        ("host", f"{_ODD}@db.library.example"),
        ("url", f"postgresql://reader:{_ODD}/x@db.library.example/branch"),
        ("url", f"postgresql://reader:{_ODD}?x@db.library.example/branch"),
        ("url", f"postgresql://reader:{_ODD}#x@db.library.example/branch"),
        ("url", f"postgresql://reader:{_ODD} x@db.library.example/branch"),
        ("url", f"postgresql:/reader:{_ODD}@db.library.example/branch"),
        ("url", f"//reader:{_ODD}@db.library.example/branch"),
        ("url", f"https:reader:{_ODD}@db.library.example/branch"),
        ("url", "https:\\\\reader:" + _ODD + "@db.library.example/branch"),
        ("url", f"https:///reader:{_ODD}@db.library.example/branch"),
        ("url", f"reader:{_ODD}@db.library.example:5432/branch"),
        ("bootstrap_servers", f"reader:{_ODD}@broker.library.example:9092"),
        ("database", f"reader:{_ODD}@db.library.example"),
        ("url", f"https://store.library.example/o?sig={_ODD}"),
        ("url", f"https://store.library.example/o?X-Amz-Signature={_ODD}"),
        ("endpoint", f"https://store.library.example/o?X-Goog-Signature={_ODD}"),
    ],
)
def test_a_user_and_password_is_not_sent_whatever_the_shape_of_the_value(
    field: str, written: str
) -> None:
    assert _ODD not in repr(redact_source_connection({field: written}))


def test_a_list_keeps_what_may_be_sent_and_leaves_out_the_rest() -> None:
    sent = redact_source_connection(
        {
            "bootstrap_servers": [
                f"reader:{_ODD}@broker1.library.example:9092",
                "broker2.library.example:9092",
            ]
        }
    )

    assert sent == {"bootstrap_servers": ["broker2.library.example:9092"]}


@pytest.mark.parametrize(
    "database",
    [
        f"reader:{_ODD}@db.library.example",
        f"postgresql://reader:{_ODD}@db.library.example/branch",
    ],
)
def test_a_database_that_holds_a_user_and_password_is_named_in_no_id(database: str) -> None:
    contract = {
        "builds": [
            {
                "id": "ingest",
                "properties": {
                    "source": {
                        "kind": "postgres",
                        "mode": "full_refresh",
                        "streams": ["members"],
                        "connection": {"database": database},
                    }
                },
            }
        ]
    }

    [port] = builds_to_canonical_input_ports(contract)

    assert _ODD not in repr(port)
    assert port["source_system_id"] == "postgres"
    assert port["contract_id"] == "postgres://default/members"


def test_a_plain_database_still_names_the_source_system_and_the_contract_id() -> None:
    contract = {
        "builds": [
            {
                "id": "ingest",
                "properties": {
                    "source": {
                        "kind": "postgres",
                        "mode": "full_refresh",
                        "streams": ["members"],
                        "connection": {"database": "branch"},
                    }
                },
            }
        ]
    }

    [port] = builds_to_canonical_input_ports(contract)

    assert port["source_system_id"] == "postgres-branch"
    assert port["contract_id"] == "postgres://branch/members"
