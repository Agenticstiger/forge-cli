# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The GCP emulator lane on floci-gcp: the Google clients, ``fluid verify`` and ``fluid test``.

One floci-gcp container (``tests/_infrastructure/floci_gcp.py``) serves BigQuery, Cloud
Storage and Pub/Sub. These tests prove each API answers the official Python client, then run
the real ``fluid verify`` and ``fluid test`` against a BigQuery table on it: a table that
matches its contract passes ``--strict``, and one missing a declared column fails it.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from tests._infrastructure.floci_gcp import FlociGcp, floci_gcp  # noqa: F401  (fixture)

pytestmark = [pytest.mark.integration, pytest.mark.emulated_heavy]


def _name(prefix: str) -> str:
    """A name no other test in the session uses (the container is shared)."""
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _books_table(floci: FlociGcp, dataset: str, columns: Tuple[str, ...]) -> str:
    """Create ``<dataset>.books`` with the named ``columns`` and two rows; return its table id.

    ``isbn`` is a required STRING and ``pages`` a nullable INT64.
    """
    from google.cloud import bigquery

    fields = {
        "isbn": bigquery.SchemaField("isbn", "STRING", mode="REQUIRED"),
        "pages": bigquery.SchemaField("pages", "INT64"),
    }
    client = floci.bigquery_client()
    client.create_dataset(f"{floci.project}.{dataset}", exists_ok=True)
    table_id = f"{floci.project}.{dataset}.books"
    client.delete_table(table_id, not_found_ok=True)
    client.create_table(bigquery.Table(table_id, schema=[fields[c] for c in columns]))
    rows = [{"isbn": "9780000000001", "pages": 120}, {"isbn": "9780000000002", "pages": 300}]
    errors = client.insert_rows_json(table_id, [{c: r[c] for c in columns} for r in rows])
    assert errors == []
    return table_id


def test_bigquery_table_round_trips(floci_gcp: FlociGcp) -> None:
    table_id = _books_table(floci_gcp, _name("library"), ("isbn", "pages"))
    client = floci_gcp.bigquery_client()

    table = client.get_table(table_id)
    assert [(f.name, f.field_type, f.mode) for f in table.schema] == [
        ("isbn", "STRING", "REQUIRED"),
        ("pages", "INTEGER", "NULLABLE"),
    ]
    count = list(client.query(f"SELECT COUNT(*) FROM `{table_id}`").result())[0][0]
    assert count == 2


def test_cloud_storage_object_round_trips(
    floci_gcp: FlociGcp, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("google.cloud.storage")
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage

    monkeypatch.setenv("STORAGE_EMULATOR_HOST", floci_gcp.endpoint)
    client = storage.Client(project=floci_gcp.project, credentials=AnonymousCredentials())
    bucket = client.create_bucket(_name("garden").replace("_", "-"))
    bucket.blob("beds/plants.csv").upload_from_string("plant,bed\nfern,north\n")

    assert bucket.blob("beds/plants.csv").download_as_text() == "plant,bed\nfern,north\n"


def test_pubsub_topic_round_trips(floci_gcp: FlociGcp, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("google.cloud.pubsub_v1")
    from google.cloud import pubsub_v1

    monkeypatch.setenv("PUBSUB_EMULATOR_HOST", floci_gcp.grpc_host)
    publisher = pubsub_v1.PublisherClient()
    topic = publisher.topic_path(floci_gcp.project, _name("gym-visits").replace("_", "-"))
    publisher.create_topic(name=topic)

    listed = publisher.list_topics(request={"project": f"projects/{floci_gcp.project}"})
    assert topic in {t.name for t in listed}


# ── fluid verify, the real CLI, against a BigQuery table on floci-gcp ─────


def _contract(project: str, dataset: str) -> Dict[str, Any]:
    """A FLUID 0.7.7 contract with one BigQuery table: ``isbn`` (required) and ``pages``."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.books",
        "name": "Books",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "books",
                "kind": "table",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {"project": project, "dataset": dataset, "table": "books"},
                },
                "contract": {
                    "schema": [
                        {"name": "isbn", "type": "string", "required": True},
                        {"name": "pages", "type": "integer"},
                    ]
                },
            }
        ],
    }


def _fluid(args: List[str], cwd: Path, env: Dict[str, str]) -> subprocess.CompletedProcess:
    """Run the real ``fluid`` CLI; a wide terminal keeps each report line on one line."""
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=cwd,
        env={**env, "COLUMNS": "200"},
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.fixture
def books_contract(floci_gcp: FlociGcp, tmp_path: Path) -> Dict[str, Any]:
    """A contract for a fresh dataset, and a ``fluid`` environment that sees only floci-gcp."""
    dataset = _name("library")
    work = tmp_path / "product"
    work.mkdir()
    path = work / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(floci_gcp.project, dataset)), encoding="utf-8")
    return {"dataset": dataset, "dir": work, "env": floci_gcp.process_env(tmp_path / "home")}


@pytest.mark.parametrize(
    ("columns", "returncode", "reported"),
    [
        (("isbn", "pages"), 0, "All 2 column names match specification"),
        (("isbn",), 1, "Missing in table: pages"),
    ],
    ids=["table-matches-its-contract", "table-misses-a-declared-column"],
)
def test_fluid_verify_strict_compares_a_bigquery_table_with_its_contract(
    floci_gcp: FlociGcp,
    books_contract: Dict[str, Any],
    columns: Tuple[str, ...],
    returncode: int,
    reported: str,
) -> None:
    _books_table(floci_gcp, books_contract["dataset"], columns)

    result = _fluid(
        ["verify", "contract.fluid.yaml", "--strict", "--fail-on-warning"],
        books_contract["dir"],
        books_contract["env"],
    )

    assert result.returncode == returncode, result.stdout + result.stderr
    assert reported in result.stdout


@pytest.mark.parametrize(
    ("columns", "returncode", "reported"),
    [
        (("isbn", "pages"), 0, "All fields match"),
        (("isbn",), 1, "Field 'pages' is missing from actual schema"),
    ],
    ids=["table-matches-its-contract", "table-misses-a-declared-column"],
)
def test_fluid_test_strict_checks_a_bigquery_table_at_its_flat_location(
    floci_gcp: FlociGcp,
    books_contract: Dict[str, Any],
    columns: Tuple[str, ...],
    returncode: int,
    reported: str,
) -> None:
    _books_table(floci_gcp, books_contract["dataset"], columns)

    result = _fluid(
        ["test", "contract.fluid.yaml", "--provider", "gcp", "--strict", "--no-cache"],
        books_contract["dir"],
        books_contract["env"],
    )

    assert result.returncode == returncode, result.stdout + result.stderr
    assert reported in result.stdout


def test_fluid_test_reads_a_dropped_column_live_and_names_a_cached_schema(
    floci_gcp: FlociGcp, books_contract: Dict[str, Any], tmp_path: Path
) -> None:
    """A column dropped after a passing run fails the next ``fluid test``. With ``--cache`` the
    schema read before the drop still answers, and the report says it came from the cache."""
    env = {**books_contract["env"], "HOME": str(tmp_path / "home")}
    run = ["test", "contract.fluid.yaml", "--provider", "gcp", "--strict"]

    _books_table(floci_gcp, books_contract["dataset"], ("isbn", "pages"))
    filled = _fluid([*run, "--cache"], books_contract["dir"], env)
    _books_table(floci_gcp, books_contract["dataset"], ("isbn",))
    cached = _fluid([*run, "--cache"], books_contract["dir"], env)
    live = _fluid(run, books_contract["dir"], env)

    assert filled.returncode == 0, filled.stdout + filled.stderr
    assert "from the cache" not in filled.stdout
    assert cached.returncode == 0, cached.stdout + cached.stderr
    assert "schema read from the cache for 1 resource(s)" in cached.stdout
    assert live.returncode == 1, live.stdout + live.stderr
    assert "Field 'pages' is missing from actual schema" in live.stdout
