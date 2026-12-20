# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No export leaves the machine carrying a build's connection details.

``fluid generate artifacts`` writes documents that are made to be published: to a catalog,
to a release archive, to a consumer. A build's source system, its host variables and the
names of its credential variables are implementation detail a consumer does not need, and a
literal credential in the contract must never reach any of them.

One contract is stuffed with secret-shaped values in every place a build, a binding or a
server can hold a connection. Every emit format in ``EMIT_KEYS`` then runs over it, and the
output must hold none of:

* a ``{{ env.* }}`` or ``{{ secret.* }}`` placeholder;
* a credential key name (``password``, ``token``, ``connection`` ...);
* URL userinfo (a user and password in front of the host);
* any of the sentinel values planted in the contract.

The test walks ``EMIT_KEYS``, so a new emit format cannot be added without being scanned:
``test_every_emit_key_has_a_case`` fails until it has a case.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from fluid_build.forge.core.artifact_fanout import EMIT_KEYS, run_fanout

pytestmark = pytest.mark.unit

# Values the contract carries. Each is unique, so a hit names the field it came from.
_SECRET_VALUES = (
    "LIB-HOST-SENTINEL",
    "LIB-USER-SENTINEL",
    "lib-s3cret-0001",
    "lib-s3cret-0002",
    "lib-s3cret-0003",
    "lib-s3cret-0004",
    "lib-s3cret-0005",
    "lib-s3cret-0006",
    "lib-s3cret-0007",
    "lib-s3cret-0008",
    "lib-s3cret-0009",
)
# The names of the environment variables the contract's placeholders read.
_ENV_NAMES = (
    "LIB_SOURCE_PASSWORD",
    "LIB_SOURCE_HOST",
    "LIB_SOURCE_USER",
    "LIB_BINDING_TOKEN",
    "LIB_API_TOKEN",
)

# A scheduler DAG runs inside the operator's own orchestrator and hands the run the
# environment variables the contract reads, so it names them (``CONTRACT_ENV_NAMES``).
# It is a deployment file, not a document made to be published: the names may appear,
# a value, a placeholder or URL userinfo may not.
_NAMES_ENV_VARIABLES = frozenset({"schedule"})

_PLACEHOLDER = re.compile(r"\{\{\s*(?:env|secret)\.", re.IGNORECASE)
_USERINFO = re.compile(r"://[^/\s:@]+:[^/\s@]+@")

# Key names that carry a credential, or the block one sits in.
_CREDENTIAL_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "api_key",
        "apikey",
        "access_key",
        "secret_key",
        "private_key",
        "credentials",
        "connection",
        "connection_string",
        "dsn",
    }
)

_CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "sample.loans_v1",
    "name": "Sample Loans",
    "description": "Loans of a sample library.",
    "domain": "Lending",
    "metadata": {
        "productType": "ADP",
        "owner": {"team": "library-team", "slack": "#library-team"},
    },
    "exposes": [
        {
            "exposeId": "loans",
            "title": "Loans",
            "version": "1.0.0",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "data/loans/loans.parquet"},
                "properties": {
                    "password": "lib-s3cret-0003",  # pragma: allowlist secret
                    "api_key": "{{ secret.LIB_BINDING_TOKEN }}",
                    # A key that only describes a secret holds a label, not a value like these.
                    "token_provider": "lib-s3cret-0008",  # pragma: allowlist secret
                    "api_key_source": "lib-s3cret-0009",  # pragma: allowlist secret
                },
            },
            "contract": {
                "schema": [
                    {"name": "loan_id", "type": "STRING", "required": True},
                    {"name": "member_id", "type": "STRING", "required": True},
                ]
            },
            "qos": {"availability": "99.5%", "freshnessSLO": "PT26H"},
        },
        {
            # A binding whose location holds a URL with its user and password, and a path
            # that names a credential variable: both are copied into servers, object names
            # and access URLs, which are published with the contract.
            "exposeId": "archive",
            "title": "Archive",
            "version": "1.0.0",
            "kind": "table",
            "binding": {
                "platform": "aws",
                "format": "csv",
                "location": {
                    "bucket": "lib-archive",
                    "path": "{{ env.LIB_API_TOKEN }}",
                    "endpointUrl": "http://minio:lib-s3cret-0004@minio.example:9000",  # pragma: allowlist secret
                },
            },
            "contract": {"schema": [{"name": "loan_id", "type": "STRING", "required": True}]},
        },
        {
            # A host with its user and password in it, a URL with one slash after its scheme and
            # a link whose token parameter has a percent-encoded name: shapes a URL check can miss.
            "exposeId": "reports",
            "title": "Reports",
            "version": "1.0.0",
            "kind": "table",
            "binding": {
                "platform": "postgres",
                "format": "postgres_table",
                "location": {
                    "host": "libreader:lib-s3cret-0005@db.library.example",
                    "port": 5432,
                    "database": "reports",
                    "schema": "public",
                    "endpointUrl": "https:/libreader:lib-s3cret-0006@minio.example/x",
                    "url": "https://files.example/x?t%6fken=lib-s3cret-0007",
                },
            },
            "contract": {"schema": [{"name": "report_id", "type": "STRING", "required": True}]},
        },
    ],
    "builds": [
        {
            "id": "ingest_loans",
            "pattern": "acquisition",
            "engine": "duckdb",
            "properties": {
                "source": {
                    "kind": "postgres",
                    "mode": "full_refresh",
                    "connection": {
                        "host": "{{ env.LIB_SOURCE_HOST }}",
                        "user": "{{ env.LIB_SOURCE_USER }}",
                        "password": "{{ env.LIB_SOURCE_PASSWORD }}",
                    },
                    "streams": ["public.loans"],
                },
                "connection_string": "postgres://LIB-USER-SENTINEL:lib-s3cret-0002@LIB-HOST-SENTINEL:5432/loans",  # pragma: allowlist secret
                "token": "lib-s3cret-0001",
            },
            "execution": {"trigger": {"type": "schedule", "schedule": "0 4 * * *"}},
            "outputs": ["loans"],
        }
    ],
}

# One case per emit key. A format that writes nothing for this contract says why.
_CASES: Dict[str, str] = {
    "odps-bitol": "",
    "odcs": "",
    "opds": "",
    "schedule": "",
    "policies": "",
    "spark": "no spark build in the contract",
    "pyspark-schema": "",
    "custom-scaffold": "no customScaffold block in the contract",
}


def _nodes(node: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    """Every ``(path, key-or-value)`` of a parsed document: each key, then each string value."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield f"{path}/{key}", key
            yield from _nodes(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _nodes(item, f"{path}[{index}]")
    elif isinstance(node, str):
        yield path, node


def _carried(text: str, parsed: Any, *, env_names_allowed: bool = False) -> List[str]:
    found: List[str] = []
    if match := _PLACEHOLDER.search(text):
        found.append(f"placeholder {match.group(0)!r}")
    if match := _USERINFO.search(text):
        found.append(f"URL userinfo {match.group(0)!r}")
    sentinels = _SECRET_VALUES if env_names_allowed else _SECRET_VALUES + _ENV_NAMES
    found.extend(f"sentinel {s!r}" for s in sentinels if s in text)
    for where, item in _nodes(parsed):
        if isinstance(item, str) and item.lower() in _CREDENTIAL_KEYS and where.endswith(item):
            found.append(f"credential key {item!r} at {where}")
    return found


def _parse(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    if path.suffix in {".yaml", ".yml"}:
        return list(yaml.safe_load_all(text))
    return None


def test_every_emit_key_has_a_case() -> None:
    assert set(_CASES) == set(EMIT_KEYS)


@pytest.mark.parametrize("key", EMIT_KEYS)
def test_an_emit_format_carries_no_connection_detail(key: str, tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.fluid.yaml"
    contract_path.write_text(yaml.safe_dump(_CONTRACT, sort_keys=False), encoding="utf-8")
    out = tmp_path / "out"

    run_fanout(
        contract_path,
        out,
        emit_raw=key,
        manifest_path=None,
        logger=logging.getLogger("test.exports_no_secrets"),
    )

    files = sorted(p for p in out.rglob("*") if p.is_file() and p.name != "MANIFEST.json")
    if not files:
        pytest.skip(_CASES[key] or f"{key} wrote nothing for this contract")

    carried: List[str] = []
    for file in files:
        text = file.read_text(encoding="utf-8", errors="replace")
        for found in _carried(text, _parse(file), env_names_allowed=key in _NAMES_ENV_VARIABLES):
            carried.append(f"{file.relative_to(out)}: {found}")
    assert not carried, "export carries connection detail:\n" + "\n".join(carried)
