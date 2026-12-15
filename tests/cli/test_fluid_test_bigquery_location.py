# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` finds a BigQuery table where the 0.7 schemas put it: the flat binding location.

``$defs.bindingLocation`` allows ``project``, ``dataset`` and ``table`` directly under
``binding.location`` and forbids a ``properties`` block, so the live check must read those
keys, as ``fluid verify`` and the OpenTofu emitter do. An older contract's
``location.properties`` block is still read. No Google library is needed: the BigQuery client
is a stand-in.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.build_runners import _bigquery_load
from fluid_build.cli import contract_validation
from fluid_build.cli.contract_validation import ContractValidator
from fluid_build.cli.test import _SKIP, _build_check_rows
from fluid_build.providers import bigquery_validation
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider

pytestmark = pytest.mark.unit

PROJECT = "garden-demo-001"


def _contract(location: Dict[str, Any]) -> Dict[str, Any]:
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
                "binding": {"platform": "gcp", "format": "bigquery_table", "location": location},
                "contract": {
                    "schema": [
                        {"name": "isbn", "type": "string", "required": True},
                        {"name": "pages", "type": "integer"},
                    ]
                },
            }
        ],
    }


def _field(name: str, field_type: str, mode: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        name=name, field_type=field_type, mode=mode, description=None, fields=()
    )


class _Client:
    """A BigQuery client that serves one table and records which table was asked for."""

    def __init__(self, columns: List[Tuple[str, str, str]]) -> None:
        self.asked: List[str] = []
        self.table = types.SimpleNamespace(
            schema=[_field(*column) for column in columns],
            num_rows=2,
            num_bytes=20,
            modified=None,
            table_type="TABLE",
            location="EU",
            created=None,
            description=None,
        )

    def list_datasets(self, max_results: Optional[int] = None) -> List[Any]:
        return []

    def get_table(self, fqn: str) -> Any:
        self.asked.append(fqn)
        return self.table


BOTH_COLUMNS = [("isbn", "STRING", "REQUIRED"), ("pages", "INTEGER", "NULLABLE")]


def _validate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    location: Dict[str, Any],
    columns: List[Tuple[str, str, str]] = BOTH_COLUMNS,
    **options: Any,
) -> Tuple[Any, _Client]:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(location)), encoding="utf-8")
    client = _Client(columns)
    monkeypatch.setattr(contract_validation, "BIGQUERY_AVAILABLE", True)
    monkeypatch.setattr(BigQueryValidationProvider, "client", property(lambda self: client))
    validator = ContractValidator(
        path, provider_name="gcp", use_cache=False, track_history=False, **options
    )
    return validator.validate(), client


def _messages(report: Any, *categories: str) -> List[str]:
    return [i.message for i in report.issues if i.category in categories]


def test_a_flat_location_reaches_the_live_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flat = {"project": PROJECT, "dataset": "library", "table": "books"}
    report, client = _validate(tmp_path, monkeypatch, flat, project=PROJECT)

    assert client.asked and set(client.asked) == {f"{PROJECT}.library.books"}
    assert _messages(report, "binding") == []
    assert report.resources_compared == 1


def test_a_flat_location_reports_a_missing_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flat = {"project": PROJECT, "dataset": "library", "table": "books"}
    report, _ = _validate(
        tmp_path, monkeypatch, flat, columns=[("isbn", "STRING", "REQUIRED")], project=PROJECT
    )

    assert any("pages" in m for m in _messages(report, "missing_field"))


def test_the_older_properties_block_is_still_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = {"properties": {"project": PROJECT, "dataset": "shelf", "table": "books"}}
    report, client = _validate(tmp_path, monkeypatch, legacy, project=PROJECT)

    assert set(client.asked) == {f"{PROJECT}.shelf.books"}
    assert report.resources_compared == 1


def test_an_env_template_in_the_location_is_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOKS_DATASET", "library_test")
    flat = {"project": PROJECT, "dataset": "{{ env.BOOKS_DATASET }}", "table": "books"}
    _, client = _validate(tmp_path, monkeypatch, flat, project=PROJECT)

    assert set(client.asked) == {f"{PROJECT}.library_test.books"}


def test_a_location_with_no_project_takes_the_server_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flat = {"dataset": "library", "table": "books"}
    _, client = _validate(tmp_path, monkeypatch, flat, project=PROJECT, server="garden-demo-002")

    assert set(client.asked) == {"garden-demo-002.library.books"}


def test_the_provider_names_a_flat_location_table() -> None:
    provider = BigQueryValidationProvider({"project_id": PROJECT})
    flat = {"binding": {"location": {"dataset": "library", "table": "books"}}}
    legacy = {"binding": {"location": {"properties": {"dataset": "shelf", "table": "books"}}}}

    assert provider._extract_table_fqn(flat) == f"{PROJECT}.library.books"
    assert provider._extract_table_fqn(legacy) == f"{PROJECT}.shelf.books"


def test_the_provider_client_sends_no_credentials_to_an_emulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: List[Dict[str, Any]] = []
    stub = types.SimpleNamespace(Client=lambda **kwargs: made.append(kwargs) or "client")
    monkeypatch.setattr(bigquery_validation, "bigquery", stub, raising=False)
    monkeypatch.setattr(_bigquery_load, "_anonymous_credentials", lambda: "anonymous")
    monkeypatch.setenv("BIGQUERY_EMULATOR_HOST", "http://127.0.0.1:9050")

    assert BigQueryValidationProvider({"project_id": PROJECT}).client == "client"
    assert made == [{"project": PROJECT, "credentials": "anonymous"}]


def test_live_rows_are_not_green_when_the_table_was_never_reached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A non-BigQuery format with no dataset or table: the live check cannot name a table.
    location = {"project": PROJECT}
    path = tmp_path / "contract.fluid.yaml"
    contract = _contract(location)
    contract["exposes"][0]["binding"]["format"] = "parquet"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    client = _Client(BOTH_COLUMNS)
    monkeypatch.setattr(contract_validation, "BIGQUERY_AVAILABLE", True)
    monkeypatch.setattr(BigQueryValidationProvider, "client", property(lambda self: client))
    report = ContractValidator(
        path, provider_name="gcp", project=PROJECT, use_cache=False, track_history=False
    ).validate()

    rows = {name: status for status, name, _ in _build_check_rows(report)}
    assert report.resources_compared == 0
    assert client.asked == []
    for name in ("Resource exists", "Schema fields", "Row count / SLA"):
        assert rows[name] == _SKIP, name


@pytest.mark.parametrize(
    ("live_mode", "mismatched"), [("REQUIRED", False), ("NULLABLE", True)], ids=["same", "differs"]
)
def test_a_required_column_is_compared_with_the_table_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_mode: str, mismatched: bool
) -> None:
    flat = {"project": PROJECT, "dataset": "library", "table": "books"}
    columns = [("isbn", "STRING", live_mode), ("pages", "INTEGER", "NULLABLE")]
    report, _ = _validate(tmp_path, monkeypatch, flat, columns=columns, project=PROJECT)

    assert bool(_messages(report, "mode_mismatch")) is mismatched


def test_an_unset_template_variable_is_reported_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOOKS_DATASET", raising=False)
    flat = {"project": PROJECT, "dataset": "{{ env.BOOKS_DATASET }}", "table": "books"}
    report, client = _validate(tmp_path, monkeypatch, flat, project=PROJECT)

    # The location is left as written, and the check goes on to name that table.
    assert set(client.asked) == {PROJECT + ".{{ env.BOOKS_DATASET }}.books"}
    assert report.resources_compared == 1


def test_flat_keys_win_over_an_older_properties_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = {
        "project": PROJECT,
        "dataset": "library",
        "table": "books",
        "properties": {"project": PROJECT, "dataset": "shelf", "table": "old_books"},
    }
    provider = BigQueryValidationProvider({"project_id": PROJECT})
    validator = ContractValidator(
        tmp_path / "unused.yaml", provider_name="gcp", project=PROJECT, use_cache=False
    )
    live = validator._bigquery_live_expose({"id": "books", "binding": {"location": both}})

    assert live["binding"]["location"]["dataset"] == "library"
    assert provider._extract_table_fqn(live) == f"{PROJECT}.library.books"
