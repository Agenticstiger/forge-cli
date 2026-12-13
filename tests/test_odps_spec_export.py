# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--format odps-v4.1`` writes documents that conform to the official schema.

Each case is a defect that shipped: arrays where the schema has objects, a
description object copied into a string field, a file path in ``accessURL``, a
FLUID rule type used as an ODPS dimension, empty strings in ``dataHolder`` and a
"✓ Wrote" line for a document that did not validate.
"""

from __future__ import annotations

import json
import logging
from argparse import Namespace
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import generate_standard
from fluid_build.cli._common import load_contract_with_overlay
from fluid_build.cli._export_env import resolve_for_export
from fluid_build.providers.opds.opds import OdpsProvider
from fluid_build.providers.opds.validator import validate_opds_structure

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test_odps_spec_export")
REPO_ROOT = Path(__file__).resolve().parents[1]
#: Every contract under ``examples/`` and ``fluid_build/templates/``: the corpus the v0.24.0
#: compat gate (tests/fragments/test_compat_gate.py) compared this export on before #1297.
EXAMPLES = sorted(REPO_ROOT.glob("examples/**/*.fluid.yaml")) + sorted(
    REPO_ROOT.glob("fluid_build/templates/**/*.fluid.yaml")
)


def _example_id(path: Path) -> str:
    return str(path.relative_to(REPO_ROOT))


def _export(contract: Dict[str, Any]) -> Dict[str, Any]:
    """The provider's envelope for one contract."""
    return OdpsProvider().render(contract)


def _load(path: Path) -> Dict[str, Any]:
    return resolve_for_export(load_contract_with_overlay(str(path), None, LOG))


def _fixture_contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.churn_signals_v1",
        "name": "Churn signals",
        "domain": "retention",
        "description": {
            "purpose": "Rank customers by their risk of leaving.",
            "usage": "Join on customer_id; refresh daily.",
            "limitations": "Not for individual pricing decisions.",
        },
        "metadata": {
            "status": "production",
            "owner": {"team": "retention-analytics", "email": "retention@example.com"},
        },
        "exposes": [
            {
                "exposeId": "churn_file",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "data/churn_signals.parquet"},
                },
                "contract": {
                    "schema": [{"name": "customer_id", "type": "string"}],
                    "dq": {
                        "rules": [
                            {
                                "id": "c1",
                                "type": "completeness",
                                "severity": "error",
                                "threshold": 0.99,
                            },
                            {"id": "u1", "type": "uniqueness", "severity": "error"},
                            {
                                "id": "v1",
                                "type": "valid_values",
                                "severity": "warn",
                                "description": "status is a known value",
                            },
                        ]
                    },
                },
            },
            {
                "exposeId": "churn_lake",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "csv",
                    "location": {"bucket": "acme-lake", "path": "curated/churn/"},
                },
                "contract": {"schema": [{"name": "customer_id", "type": "string"}]},
            },
        ],
    }


# ---------------------------------------------------------------------------
# Every example, against the official schema and the official SDK
# ---------------------------------------------------------------------------


def test_the_examples_were_found() -> None:
    found = [_example_id(p) for p in EXAMPLES]
    assert sum(p.startswith("examples/") for p in found) == 33, found
    assert sum(p.startswith("fluid_build/templates/") for p in found) == 13, found


@pytest.mark.parametrize("path", EXAMPLES, ids=_example_id)
def test_example_conforms_to_the_vendored_schema_with_format_checking(path: Path) -> None:
    rendered = _export(_load(path))
    validation = rendered["validation"]
    assert validation == {"valid": True, "errors": []}, validation["errors"]
    again = validate_opds_structure(rendered["artifacts"], version="4.1", use_full_schema=True)
    assert again["valid"] is True, again["errors"]


@pytest.fixture(scope="module")
def official_sdk() -> Any:
    """``open_data_products.odps``, imported without what the import does to YAML.

    ``open_data_products.odpc.catalog`` strips the date resolver from
    ``NoDatesSafeLoader.yaml_implicit_resolvers``, a dict that class shares with
    PyYAML's ``Resolver``. Importing the SDK therefore stops every later
    ``yaml.safe_load`` in the process from reading a date as a date, which
    failed 36 unrelated tests. The resolvers are put back after the import.
    """
    import yaml.resolver

    resolvers = yaml.resolver.Resolver.yaml_implicit_resolvers
    saved = {first: list(entries) for first, entries in resolvers.items()}
    try:
        return pytest.importorskip("open_data_products.odps")
    finally:
        resolvers.clear()
        resolvers.update(saved)


@pytest.mark.parametrize("path", EXAMPLES, ids=_example_id)
def test_example_passes_the_official_sdk_validator(path: Path, official_sdk: Any) -> None:
    doc = _export(_load(path))["artifacts"]
    assert official_sdk.OpenDataProduct.from_dict(doc).validate() is True


def test_importing_the_sdk_leaves_yaml_reading_dates(official_sdk: Any) -> None:
    import datetime

    assert official_sdk is not None
    assert yaml.safe_load("d: 2020-01-01") == {"d": datetime.date(2020, 1, 1)}


def test_the_format_checker_refuses_a_path_as_accessurl() -> None:
    """Guard the guard: without ``uri`` checking a path would pass."""
    doc = _export(_fixture_contract())["artifacts"]
    doc["product"]["dataAccess"]["default"]["accessURL"] = "data/churn_signals.parquet"
    result = validate_opds_structure(doc, version="4.1", use_full_schema=True)
    assert result["valid"] is False
    assert any("accessURL" in e for e in result["errors"]), result["errors"]


def test_the_format_checker_refuses_an_empty_email() -> None:
    doc = _export(_fixture_contract())["artifacts"]
    doc["product"]["dataHolder"]["en"]["email"] = ""
    result = validate_opds_structure(doc, version="4.1", use_full_schema=True)
    assert result["valid"] is False
    assert any("email" in e for e in result["errors"]), result["errors"]


# ---------------------------------------------------------------------------
# The mapping, on one fixture
# ---------------------------------------------------------------------------


def _product() -> Dict[str, Any]:
    return _export(_fixture_contract())["artifacts"]["product"]


def test_description_object_becomes_its_purpose_and_is_kept_in_x_fluid() -> None:
    product = _product()
    contract = _fixture_contract()
    assert product["details"]["en"]["description"] == contract["description"]["purpose"]
    assert product["x-fluid"]["description"] == contract["description"]


def test_a_string_description_stays_as_it_is() -> None:
    contract = _fixture_contract()
    contract["description"] = "Plain text."
    product = _export(contract)["artifacts"]["product"]
    assert product["details"]["en"]["description"] == "Plain text."
    assert "description" not in product["x-fluid"]


def test_data_access_is_an_object_keyed_default_then_the_expose_id() -> None:
    access = _product()["dataAccess"]
    assert isinstance(access, dict)
    assert list(access) == ["default", "churn_lake"]


def test_data_access_key_is_unique_when_an_expose_is_named_default() -> None:
    contract = _fixture_contract()
    contract["exposes"][1]["exposeId"] = "default"
    assert list(_export(contract)["artifacts"]["product"]["dataAccess"]) == [
        "default",
        "default-2",
    ]


def test_a_local_path_is_not_an_access_url_but_s3_is() -> None:
    access = _product()["dataAccess"]
    assert "accessURL" not in access["default"]
    assert access["churn_lake"]["accessURL"] == "s3://acme-lake/curated/churn/"


def test_output_port_type_and_format_follow_the_location_and_the_enum() -> None:
    access = _product()["dataAccess"]
    # A Parquet file is a file, and ODPS has no format value for Parquet.
    assert access["default"]["outputPortType"] == "file"
    assert "format" not in access["default"]
    assert access["churn_lake"]["outputPortType"] == "file"
    assert access["churn_lake"]["format"] == "CSV"


@pytest.mark.parametrize(
    ("binding", "port_type"),
    [
        (
            {
                "platform": "bigquery",
                "format": "bigquery_table",
                "location": {"project": "p", "dataset": "d", "table": "t"},
            },
            "SQL",
        ),
        (
            {"platform": "snowflake", "location": {"database": "D", "schema": "S", "table": "T"}},
            "SQL",
        ),
        ({"platform": "rest", "format": "json", "location": "https://api.example.com/v1"}, "API"),
        (
            {"platform": "gcp", "format": "parquet", "location": {"bucket": "b", "path": "x/"}},
            "file",
        ),
    ],
)
def test_output_port_type_by_location_kind(binding: Dict[str, Any], port_type: str) -> None:
    contract = _fixture_contract()
    contract["exposes"] = [{"exposeId": "e", "kind": "table", "binding": binding}]
    item = _export(contract)["artifacts"]["product"]["dataAccess"]["default"]
    assert item["outputPortType"] == port_type


def test_bigquery_and_https_locations_are_access_urls() -> None:
    contract = _fixture_contract()
    contract["exposes"] = [
        {
            "exposeId": "a",
            "kind": "table",
            "binding": {
                "platform": "bigquery",
                "location": {"project": "p", "dataset": "d", "table": "t"},
            },
        },
        {
            "exposeId": "b",
            "kind": "api",
            "binding": {"platform": "rest", "location": "https://api.example.com/v1"},
        },
    ]
    access = _export(contract)["artifacts"]["product"]["dataAccess"]
    assert access["default"]["accessURL"] == "bigquery://p.d.t"
    assert access["b"]["accessURL"] == "https://api.example.com/v1"


def test_quality_dimensions_come_from_the_rule_type_table() -> None:
    declarative = _product()["dataQuality"]["declarative"]
    assert isinstance(declarative, dict)
    dimensions = declarative["default"]["dimensions"]
    assert [d["dimension"] for d in dimensions] == ["completeness", "uniqueness", "conformity"]
    assert dimensions[0]["objective"] == 99
    assert all(isinstance(d["objective"], int) and d["unit"] == "percentage" for d in dimensions)


def test_the_dimension_table_is_the_odcs_one() -> None:
    from fluid_build.providers.odcs.mappers import quality
    from fluid_build.providers.opds import opds

    assert opds._DQ_LIBRARY_METRICS is quality._DQ_LIBRARY_METRICS


def test_an_odps_dimension_maps_to_itself_and_any_other_type_is_left_out() -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["contract"]["dq"]["rules"] = [
        {"id": "a", "type": "accuracy", "severity": "error"},
        {"id": "f", "type": "freshness", "severity": "error"},
        {"id": "s", "type": "schema", "severity": "error"},
    ]
    dq = _export(contract)["artifacts"]["product"]["dataQuality"]
    assert [d["dimension"] for d in dq["declarative"]["default"]["dimensions"]] == ["accuracy"]


def test_no_dimension_left_means_no_data_quality_block() -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["contract"]["dq"]["rules"] = [
        {"id": "f", "type": "freshness", "severity": "error"}
    ]
    assert "dataQuality" not in _export(contract)["artifacts"]["product"]


def test_sla_declarative_is_an_object_of_definitions_with_dimensions() -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["qos"] = {"availability": "99.9%"}
    declarative = _export(contract)["artifacts"]["product"]["SLA"]["declarative"]
    assert isinstance(declarative, dict)
    assert isinstance(declarative["default"]["dimensions"], list)


def test_data_holder_is_per_language_without_empty_strings() -> None:
    holder = _product()["dataHolder"]
    assert list(holder) == ["en"]
    assert holder["en"]["legalName"] == "retention-analytics"
    assert holder["en"]["email"] == "retention@example.com"
    assert all(isinstance(v, str) and v for v in holder["en"].values())


def test_data_holder_is_left_out_without_a_legal_name() -> None:
    contract = _fixture_contract()
    contract["metadata"]["owner"] = {"email": "x@example.com"}
    assert "dataHolder" not in _export(contract)["artifacts"]["product"]


def test_the_rest_of_the_document_is_unchanged() -> None:
    doc = _export(_fixture_contract())["artifacts"]
    assert doc["version"] == "4.1"
    assert doc["schema"].endswith("/source/schema/odps.json")
    assert doc["product"]["_legacy"]["dataProductId"] == "demo.churn_signals_v1"
    assert doc["product"]["x-fluid"]["originalId"] == "demo.churn_signals_v1"


def test_the_provider_exposes_the_validation_result() -> None:
    rendered = _export(_fixture_contract())
    assert rendered["validation"] == {"valid": True, "errors": []}


def test_validation_is_absent_when_it_is_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODPS_VALIDATE_OUTPUT", "false")
    assert "validation" not in _export(_fixture_contract())


def test_the_validation_failure_event_spells_odps(caplog: pytest.LogCaptureFixture) -> None:
    def invalid(self: OdpsProvider, artifact: Dict[str, Any]) -> Dict[str, Any]:
        return {"valid": False, "errors": ["product: broken"]}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(OdpsProvider, "_validate_opds_artifact", invalid)
        with caplog.at_level(logging.WARNING):
            rendered = _export(_fixture_contract())
    assert rendered["validation"] == {"valid": False, "errors": ["product: broken"]}
    assert [r.message for r in caplog.records if "validation failed" in r.message] == [
        "ODPS v4.1 validation failed"
    ]


# ---------------------------------------------------------------------------
# The CLI says plainly whether the document conforms
# ---------------------------------------------------------------------------


def _run_cli(tmp_path: Path, contract: Dict[str, Any]) -> tuple[int, Path]:
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract), encoding="utf-8")
    out = tmp_path / "product.json"
    args = Namespace(
        standard_format="odps-v4.1",
        contract=str(source),
        out=str(out),
        env=None,
        list_formats=False,
    )
    return generate_standard.run(args, LOG), out


def test_cli_reports_a_conforming_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out = _run_cli(tmp_path, _fixture_contract())
    captured = capsys.readouterr()
    assert rc == 0
    assert "✓ Wrote 1 Open Data Product Specification v4.1 doc to" in captured.out.replace("\n", "")
    assert "does not conform to" not in captured.err


def test_cli_says_when_the_document_does_not_conform(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    errors: List[str] = [
        "product.dataAccess.default.accessURL: 'x' is not a 'uri'",
        "product.dataHolder: broken",
        "product.SLA: broken",
    ]
    monkeypatch.setattr(
        OdpsProvider,
        "_validate_opds_artifact",
        lambda self, artifact: {"valid": False, "errors": errors},
    )
    rc, out = _run_cli(tmp_path, _fixture_contract())
    captured = capsys.readouterr()
    assert rc == 1
    assert out.is_file() and json.loads(out.read_text())["version"] == "4.1"
    # Another test may have routed log records to stderr; the report is the last line.
    stderr = captured.err.strip().splitlines()[-1]
    assert stderr.startswith("✗ ")
    assert "does not conform to the Open Data Product Specification v4.1" in stderr
    assert "product.dataAccess.default.accessURL" in stderr
    assert stderr.endswith("(and 2 more)")
    assert "✓" not in captured.out


def test_cli_counts_the_errors_the_validator_cut_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = [f"p{i}: bad" for i in range(10)] + ["... and 5 more errors"]
    monkeypatch.setattr(
        OdpsProvider,
        "_validate_opds_artifact",
        lambda self, artifact: {"valid": False, "errors": errors},
    )
    rc, _ = _run_cli(tmp_path, _fixture_contract())
    assert rc == 1
    assert capsys.readouterr().err.strip().splitlines()[-1].endswith("p0: bad (and 14 more)")


def test_cli_with_validation_off_confirms_the_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ODPS_VALIDATE_OUTPUT", "false")
    rc, out = _run_cli(tmp_path, _fixture_contract())
    captured = capsys.readouterr()
    assert rc == 0 and out.is_file()
    assert "✓ Wrote 1 Open Data Product Specification v4.1 doc" in captured.out.replace("\n", "")


# ---------------------------------------------------------------------------
# Help text names both standards and ranks neither
# ---------------------------------------------------------------------------

_RANKING_WORDS = ("center-stage", "centre-stage", "canonical", "secondary", "opt-in", "back-pocket")


def _help_text() -> str:
    import argparse

    parser = argparse.ArgumentParser(prog="fluid generate")
    generate_standard.register_subcommand(parser.add_subparsers())
    sub = parser._subparsers._group_actions[0].choices["standard"]  # type: ignore[union-attr]
    return parser.format_help() + sub.format_help()


def test_help_names_both_standards_and_ranks_neither(capsys: pytest.CaptureFixture[str]) -> None:
    generate_standard.run(Namespace(list_formats=True), LOG)
    text = _help_text() + capsys.readouterr().out + (generate_standard.__doc__ or "")
    flat = " ".join(text.split())
    assert "Bitol's Open Data Product Standard v1.0.0" in flat
    assert "Open Data Product Specification v4.1 (Linux Foundation)" in flat
    assert "share the initials ODPS" in flat
    lowered = flat.lower()
    for word in (*_RANKING_WORDS, "lf/odpi"):
        assert word not in lowered, word


def test_the_deprecation_banner_ranks_neither(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "c.fluid.yaml"
    source.write_text(yaml.safe_dump(_fixture_contract()), encoding="utf-8")
    args = Namespace(
        standard_format="opds",
        contract=str(source),
        out=str(tmp_path / "o.json"),
        env=None,
        list_formats=False,
    )
    assert generate_standard.run(args, LOG) == 0
    err = " ".join(capsys.readouterr().err.split()).lower()
    assert "deprecated alias" in err
    for word in (*_RANKING_WORDS, "lf/odpi"):
        assert word not in err, word


def test_the_registry_label_names_the_specification_neutrally() -> None:
    from fluid_build.providers._exporters import _BUILTINS

    labels = {row[0]: row[3] for row in _BUILTINS}
    assert labels["odps-v4.1"] == "Open Data Product Specification v4.1 (Linux Foundation)"


# ---------------------------------------------------------------------------
# SLA only from what the contract declares; no credentials in accessURL
# ---------------------------------------------------------------------------


def test_no_availability_is_invented() -> None:
    product = _product()
    assert "SLA" not in product


def test_a_declared_availability_still_maps() -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["qos"] = {"availability": "99.5%"}
    sla = _export(contract)["artifacts"]["product"]["SLA"]
    assert sla["availability"]["target"] == "99.5%"
    assert sla["declarative"]["default"]["dimensions"] == [
        {"dimension": "uptime", "objective": "99.5", "unit": "percent"}
    ]


def test_a_schedule_alone_gives_no_uptime_dimension() -> None:
    contract = _fixture_contract()
    contract["builds"] = [
        {"id": "b", "execution": {"trigger": {"type": "schedule", "cron": "0 * * * *"}}}
    ]
    sla = _export(contract)["artifacts"]["product"]["SLA"]
    assert "availability" not in sla
    assert [d["dimension"] for d in sla["declarative"]["default"]["dimensions"]] == [
        "updateFrequency"
    ]


# A made-up URL with a password in it, for the test that strips credentials.
_URL_WITH_PASSWORD = "postgres://user:pass@host:5432/db"  # pragma: allowlist secret


_SECRET = "S3CR3T"  # pragma: allowlist secret

_LEAKING_URLS = [
    f"postgres://admin:{_SECRET}@db.internal:5432/sales",
    f"https://u:{_SECRET}@h/p",
    f"https://h/p?pwd={_SECRET}",
    f"https://h/p?pass={_SECRET}",
    f"https://h/p?auth={_SECRET}",
    f"https://h/p?access={_SECRET}",
    f"https://h/p?code={_SECRET}",
    f"https://h/p?jwt={_SECRET}",
    f"https://h/p;jsessionid={_SECRET}",
    f"https://h/p#{_SECRET}",
    f"postgres://u:pa#{_SECRET}@h/db",
    f"postgres://u:pa?{_SECRET}@h/db",
    f"https://acct.blob.core.windows.net/c/b?sv=2022-11-02&sig={_SECRET}",
    f"https://b.s3.amazonaws.com/k?X-Amz-Signature={_SECRET}",
    f"postgres://u:pa/{_SECRET}@h/db",
]


@pytest.mark.parametrize("url", _LEAKING_URLS)
def test_no_secret_reaches_the_document(url: str) -> None:
    """The secret is nowhere in the document: not accessURL, not ``_legacy``,
    not ``x-fluid``, whether the location is a string or a dict."""
    contract = _fixture_contract()
    contract["builds"] = [{"id": "b", "properties": {"source": url}}]
    contract["consumes"] = [{"id": "up", "ref": url}]
    contract["exposes"] = [
        {
            "exposeId": "as_string",
            "kind": "table",
            "binding": {"platform": "rest", "location": url},
        },
        {
            "exposeId": "as_dict",
            "kind": "table",
            "binding": {
                "platform": "rest",
                "location": {"url": url, "dsn": url, "password": _SECRET, "api_key": _SECRET},
            },
        },
    ]
    document = _export(contract)["artifacts"]
    assert _SECRET not in json.dumps(document)
    for item in document["product"]["dataAccess"].values():
        assert "@" not in item.get("accessURL", "")


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        (f"postgres://user:{_SECRET}@host:5432/db", "postgres://host:5432/db"),
        ("s3://bucket/path", "s3://bucket/path"),
        ("gs://b/p", "gs://b/p"),
        ("bigquery://p.d.t", "bigquery://p.d.t"),
        ("https://host:8443/v1/x?page=2#top", "https://host:8443/v1/x"),
        ("file:///tmp/x.parquet", None),
        ("data/x.parquet", None),
        ("urn:isbn:1", None),
        ("https:///path", None),
    ],
)
def test_access_url_is_scheme_host_port_and_path(location: str, expected: Any) -> None:
    contract = _fixture_contract()
    contract["exposes"] = [
        {"exposeId": "e", "kind": "table", "binding": {"platform": "rest", "location": location}}
    ]
    item = _export(contract)["artifacts"]["product"]["dataAccess"]["default"]
    assert item.get("accessURL") == expected


def test_a_location_dict_keeps_urls_without_secrets_and_drops_secret_keys() -> None:
    contract = _fixture_contract()
    contract["exposes"] = [
        {
            "exposeId": "e",
            "kind": "table",
            "binding": {
                "platform": "aws",
                "location": {
                    "bucket": "b",
                    "path": "p/",
                    "endpoint": f"https://u:{_SECRET}@h:9000/x?y=1",
                    "password": _SECRET,
                },
            },
        }
    ]
    location = _export(contract)["artifacts"]["product"]["_legacy"]["outputPorts"][0]["location"]
    assert location == {"bucket": "b", "path": "p/", "endpoint": "https://h:9000/x"}


@pytest.mark.parametrize(
    ("name", "secret"),
    [
        ("password", True),
        ("PGPASSWORD", True),
        ("db_password", True),
        ("client_secret", True),
        ("authToken", True),
        ("api_key", True),
        ("apiKey", True),
        ("secretAccessKey", True),
        ("sas", True),
        ("key", False),
        ("author", False),
        ("secretRefs", False),
        ("password_env", False),
        ("secretArn", False),
        ("tokenizer", False),
        ("partition_key", False),
    ],
)
def test_is_secret_key(name: str, secret: bool) -> None:
    from fluid_build.providers.opds.opds import is_secret_key

    assert is_secret_key(name) is secret


def test_secret_named_keys_leave_x_fluid_but_references_and_ordinary_keys_stay() -> None:
    """A literal secret under a build's properties is left out; a placeholder, a
    secret's name, a stream's message key and a column named ``key`` stay."""
    contract = _fixture_contract()
    contract["builds"] = [
        {
            "id": "b",
            "properties": {
                "connection": {"password": _SECRET, "user": "etl"},
                "client_secret": _SECRET,
                "apiKey": _SECRET,
                "source": {"password": "{{ env.PGPASSWORD }}"},
                "deployment": {"secretRefs": ["flink-storage"]},
                "stream": {"key": {"format": "raw"}, "schema": [{"key": {"type": "string"}}]},
                "author": "data-team",
            },
        }
    ]
    document = _export(contract)["artifacts"]
    assert _SECRET not in json.dumps(document)
    props = document["product"]["x-fluid"]["builds"][0]["properties"]
    assert props["connection"] == {"user": "etl"}
    assert "client_secret" not in props and "apiKey" not in props
    assert props["source"] == {"password": "{{ env.PGPASSWORD }}"}
    assert props["deployment"] == {"secretRefs": ["flink-storage"]}
    assert props["stream"] == {"key": {"format": "raw"}, "schema": [{"key": {"type": "string"}}]}
    assert props["author"] == "data-team"


def test_an_expose_description_object_still_validates_and_the_cli_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["description"] = {
        "purpose": "Churn scores.",
        "usage": "Join on customer_id.",
        "limitations": "Daily.",
    }
    rendered = _export(contract)
    assert rendered["validation"] == {"valid": True, "errors": []}
    access = rendered["artifacts"]["product"]["dataAccess"]["default"]
    assert access["description"] == {"en": "Churn scores."}
    rc, _ = _run_cli(tmp_path, contract)
    assert rc == 0
    assert "✓ Wrote" in capsys.readouterr().out.replace("\n", "")


def test_an_expose_description_object_passes_the_sdk(official_sdk: Any) -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["description"] = {"purpose": "Churn scores."}
    doc = _export(contract)["artifacts"]
    assert official_sdk.OpenDataProduct.from_dict(doc).validate() is True


def test_an_owner_email_without_an_at_sign_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.forge.core.artifact_validators import validate_opds

    contract = _fixture_contract()
    contract["metadata"]["owner"] = {"team": "learning-team", "email": "learning-team"}
    rendered = _export(contract)
    assert rendered["validation"] == {"valid": True, "errors": []}
    holder = rendered["artifacts"]["product"]["dataHolder"]["en"]
    assert holder == {"legalName": "learning-team"}
    rc, out = _run_cli(tmp_path, contract)
    assert rc == 0
    assert "✓ Wrote" in capsys.readouterr().out.replace("\n", "")
    issues = validate_opds(str(out), out.read_bytes())
    assert [i for i in issues if i.severity == "error"] == []


def test_a_date_that_fails_its_format_is_left_out() -> None:
    contract = _fixture_contract()
    contract["metadata"]["created_at"] = "last tuesday"
    rendered = _export(contract)
    assert rendered["validation"]["valid"] is True
    assert "created" not in rendered["artifacts"]["product"]["details"]["en"]


def test_uri_check_is_forges_whatever_jsonschema_has_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jsonschema

    from fluid_build.providers.opds.validator import _format_checker, is_uri

    urls = ["bigquery://example.com:proj", "https://example.com/a[1]", "data/x", "s3://b/k"]
    expected = [is_uri(u) for u in urls]
    assert expected == [True, True, False, True]
    # Absent: a bare install has no uri checker of its own.
    monkeypatch.delitem(jsonschema.FormatChecker.checkers, "uri", raising=False)
    assert [_format_checker().conforms(u, "uri") for u in urls] == expected
    # Present: a strict one that rejects everything must not win.
    monkeypatch.setitem(jsonschema.FormatChecker.checkers, "uri", (lambda v: False, ()))
    assert [_format_checker().conforms(u, "uri") for u in urls] == expected


@pytest.mark.parametrize(
    ("declared", "objective"), [(99.5, "99.5"), (99.0, 99), (100, 100), ("99.95%", "99.95")]
)
def test_a_declared_availability_objective_is_an_int_or_a_string(
    declared: Any, objective: Any
) -> None:
    contract = _fixture_contract()
    contract["metadata"]["sla"] = {"availability": {"target": declared}}
    rendered = _export(contract)
    assert rendered["validation"]["valid"] is True, rendered["validation"]
    dims = rendered["artifacts"]["product"]["SLA"]["declarative"]["default"]["dimensions"]
    assert dims == [{"dimension": "uptime", "objective": objective, "unit": "percent"}]


@pytest.mark.parametrize(
    "argv",
    [
        ["generate", "--help"],
        ["generate", "standard", "--help"],
        ["generate", "artifacts", "--help"],
        ["export-opds", "--help"],
        ["odps"],
        ["odps", "--help"],
        ["odps", "export", "--help"],
        ["--help"],
    ],
    ids=lambda argv: " ".join(argv),
)
def test_command_help_ranks_neither_odps_standard(argv: List[str]) -> None:
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=REPO_ROOT,
    )
    text = " ".join((result.stdout + result.stderr).split()).lower()
    assert "usage" in text, text[:300]
    for word in (*_RANKING_WORDS, "lf/odpi"):
        assert word not in text, (argv, word)
