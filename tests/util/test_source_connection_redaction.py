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
