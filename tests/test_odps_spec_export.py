# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--format odps-v4.1`` writes documents that conform to the official schema.

Each case is a defect that shipped: arrays where the schema has objects, a
description object copied into a string field, a file path in ``accessURL``, a
FLUID rule type used as an ODPS dimension, empty strings in ``dataHolder`` and a
success line for a document that did not validate.
"""

from __future__ import annotations

import json
import logging
import string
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
#: compat gate (tests/fragments/test_compat_gate.py) compares this export on, byte for byte except the parts that moved to the official schema.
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
                                "selector": "customer_id",
                                "severity": "error",
                                "threshold": 0.99,
                            },
                            {
                                "id": "u1",
                                "type": "uniqueness",
                                "selector": "customer_id",
                                "severity": "error",
                            },
                            {
                                "id": "v1",
                                "type": "valid_values",
                                "selector": "customer_id",
                                "severity": "warn",
                                "threshold": 1.0,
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
    doc["product"]["dataHolder"] = {"en": {"legalName": "Retention Analytics Ltd", "email": ""}}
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
    from fluid_build.providers.opds import statements

    assert statements._DQ_LIBRARY_METRICS is quality._DQ_LIBRARY_METRICS


def test_an_odps_dimension_maps_to_itself_and_any_other_type_is_left_out() -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["contract"]["dq"]["rules"] = [
        {"id": "v", "type": "validity", "selector": "customer_id", "threshold": 0.9},
        {"id": "a", "type": "accuracy", "selector": "customer_id", "threshold": 0.9},
        {"id": "f", "type": "freshness", "severity": "error"},
        {"id": "s", "type": "schema", "severity": "error"},
    ]
    dq = _export(contract)["artifacts"]["product"]["dataQuality"]
    assert [d["dimension"] for d in dq["declarative"]["default"]["dimensions"]] == ["validity"]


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
    """Only an owner that names its organisation names the legal entity ``dataHolder`` is."""
    contract = _fixture_contract()
    contract["metadata"]["owner"]["organization"] = "Retention Analytics Ltd"
    holder = _export(contract)["artifacts"]["product"]["dataHolder"]
    assert list(holder) == ["en"]
    assert holder["en"]["legalName"] == "Retention Analytics Ltd"
    assert holder["en"]["email"] == "retention@example.com"
    assert all(isinstance(v, str) and v for v in holder["en"].values())


def test_the_owner_team_is_no_legal_entity() -> None:
    product = _product()
    assert "dataHolder" not in product
    assert product["x-fluid"]["owner"] == {
        "team": "retention-analytics",
        "email": "retention@example.com",
    }


def test_data_holder_is_left_out_without_a_legal_name() -> None:
    contract = _fixture_contract()
    contract["metadata"]["owner"] = {"email": "x@example.com"}
    assert "dataHolder" not in _export(contract)["artifacts"]["product"]


def test_the_rest_of_the_document_is_unchanged() -> None:
    doc = _export(_fixture_contract())["artifacts"]
    assert doc["version"] == "4.1"
    assert doc["schema"] == "https://opendataproducts.org/v4.1/schema/odps.json"
    assert "_legacy" not in doc["product"]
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
    assert "\u2713 Wrote 1 Open Data Product Specification v4.1 doc to" in captured.out.replace(
        "\n", ""
    )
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
    assert stderr.startswith("\u2717 ")
    assert "does not conform to the Open Data Product Specification v4.1" in stderr
    assert "product.dataAccess.default.accessURL" in stderr
    assert stderr.endswith("(and 2 more)")
    assert "\u2713" not in captured.out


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
    assert "\u2713 Wrote 1 Open Data Product Specification v4.1 doc" in captured.out.replace(
        "\n", ""
    )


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
    assert "availability" not in sla  # the contract has several outputs
    assert sla["declarative"]["default"]["dimensions"] == [
        {
            "dimension": "uptime",
            "objective": "99.5",
            "unit": "percent",
            "description": "Output churn_file. The contract states no measurement period.",
        }
    ]


def test_a_schedule_alone_gives_no_uptime_dimension() -> None:
    contract = _fixture_contract()
    contract["builds"] = [
        {"id": "b", "execution": {"trigger": {"type": "schedule", "cron": "0 * * * *"}}}
    ]
    assert "SLA" not in _export(contract)["artifacts"]["product"]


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
    document = _export(contract)["artifacts"]
    assert _SECRET not in json.dumps(document)
    assert document["product"]["dataAccess"]["default"]["accessURL"] == "s3://b/p/"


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


def test_x_fluid_carries_a_build_by_allow_list() -> None:
    """A build keeps only the keys a published document may carry: its connection,
    credentials, deployment and stream settings stay in the bundle, placeholders and
    secret names included."""
    contract = _fixture_contract()
    contract["builds"] = [
        {
            "id": "b",
            "properties": {
                "connection": {"password": _SECRET, "user": "etl"},
                "client_secret": _SECRET,
                "apiKey": _SECRET,
                "source": {
                    "kind": "postgres",
                    "mode": "full_refresh",
                    "password": "{{ env.PGPASSWORD }}",
                    "streams": ["public.churn"],
                },
                "deployment": {"secretRefs": ["flink-storage"]},
                "stream": {"key": {"format": "raw"}, "schema": [{"key": {"type": "string"}}]},
                "author": "data-team",
            },
        }
    ]
    document = _export(contract)["artifacts"]
    text = json.dumps(document)
    assert _SECRET not in text and "PGPASSWORD" not in text and "flink-storage" not in text
    assert document["product"]["x-fluid"]["builds"] == [
        {
            "id": "b",
            "properties": {
                "source": {"kind": "postgres", "mode": "full_refresh", "streams": ["public.churn"]}
            },
        }
    ]


@pytest.mark.parametrize(
    "value",
    [
        f"redis:{_SECRET}@host",
        f"mailto:user:{_SECRET}@host",
        f"https://h/x%23{_SECRET}",
        f"https://h/x%3F{_SECRET}",
        f"see redis:{_SECRET}@host for the cache",
    ],
)
def test_opaque_userinfo_and_encoded_markers_do_not_reach_the_document(value: str) -> None:
    """A ``scheme:secret@host`` credential without ``//``, and an encoded ``?`` or
    ``#`` in a path, leave neither free text nor the FLUID parts."""
    contract = _fixture_contract()
    contract["description"] = value
    contract["customProps"] = {"note": value}
    document = _export(contract)["artifacts"]
    assert _SECRET not in json.dumps(document)


@pytest.mark.parametrize(
    "value",
    ["mailto:support@example.com", "Contact: team@example.com", "https://h/docs/x%2Fy"],
)
def test_plain_addresses_and_encoded_slashes_stay(value: str) -> None:
    contract = _fixture_contract()
    contract["customProps"] = {"note": value}
    document = _export(contract)["artifacts"]
    assert document["product"]["x-fluid"]["customFields"]["customProps"]["note"] == value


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
    assert "\u2713 Wrote" in capsys.readouterr().out.replace("\n", "")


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
    contract["metadata"]["owner"] = {
        "team": "learning-team",
        "email": "learning-team",
        "organization": "Learning Ltd",
    }
    rendered = _export(contract)
    assert rendered["validation"] == {"valid": True, "errors": []}
    holder = rendered["artifacts"]["product"]["dataHolder"]["en"]
    assert holder == {"legalName": "Learning Ltd"}
    rc, out = _run_cli(tmp_path, contract)
    assert rc == 0
    assert "\u2713 Wrote" in capsys.readouterr().out.replace("\n", "")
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


# ---------------------------------------------------------------------------
# One allowlist for every string; secrets nowhere (cases from the probes)
# ---------------------------------------------------------------------------

_ARN = "arn:aws:secretsmanager:eu-west-1:1:secret:x"  # pragma: allowlist secret


def _dump(node: Any) -> str:
    """The JSON of a sanitized node; a node that dropping emptied is dropped, so ``{}``."""
    from fluid_build.providers.opds import opds

    return json.dumps({} if node is opds._DROP else node)


_TOKEN_GHP = "ghp_" + _SECRET * 6
_TOKEN_AKIA = "AKIA" + (_SECRET * 3)[:16]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://api.example.com?user=me@example.com&api_key={_SECRET}", None),
        (f"https://h#t=a@b/{_SECRET}", None),
        (f"https://h/v1/{_TOKEN_GHP}/x", None),
        (f"https://h/{_TOKEN_AKIA}/x", None),
        (f"https://hooks.slack.com/services/T0/B0/{_SECRET * 3}", None),
        (f"https://h/x%3Fpassword={_SECRET}", None),
        (f"https://u@h:{_SECRET}/x", None),
        ("https://u:p@h@h2/x", "https://h2/x"),
        ("https://u:pa ss@h/db", None),
        (f"https://a:{_SECRET}\\@host/x", None),  # pragma: allowlist secret
        ("https://h:99999999/x", None),
        ("https://h:abc/x", None),
        ("https://h:/x", "https://h/x"[:0] or None),
        ("https://[::1]:8443/x", "https://[::1]:8443/x"),
        (f"https://u:{_SECRET}@[::1]:5432/db", "https://[::1]:5432/db"),
        ("https://[fe80::1%25en0]/x", "https://[fe80::1%25en0]/x"),
        ("https://\u0435xample.com/x", None),
        (f"https://h/x\n{_SECRET}", None),
        ("bigquery://example.com:proj.d.t", "bigquery://example.com:proj.d.t"),
        ("bigquery://p.d.t", "bigquery://p.d.t"),
        ("s3://bucket/path", "s3://bucket/path"),
        ("https://host:8443/v1/x?page=2#top", "https://host:8443/v1/x"),
        ("file:///tmp/x", None),
        ("mailto:u@h", None),
    ],
)
def test_safe_url_fails_closed(url: str, expected: Any) -> None:
    from fluid_build.providers.opds.opds import safe_url

    assert safe_url(url) == expected
    assert _SECRET not in (safe_url(url) or "")


@pytest.mark.parametrize(
    "name",
    [
        "password", "PGPASSWORD", "token", "accessToken", "bearer", "authorization", "Authorization",
        "auth", "cookie", "pass", "pw", "pwd", "sig", "signature", "jwt", "dsn", "connection_string",
        "connectionString", "accountKey", "AccountKey", "masterKey", "storageKey", "sshKey", "ssh_key",
        "signingKey", "hmacKey", "encryptionKey", "sharedAccessSignature", "service_account_json",
        "serviceAccountKey", "keyfile", "routing_key", "integration_key", "client_secret", "api_key",
    ],
)  # fmt: skip
def test_secret_key_names_are_secret(name: str) -> None:
    from fluid_build.providers.opds.opds import is_secret_key

    assert is_secret_key(name)


@pytest.mark.parametrize(
    "name",
    [
        "authenticationMethod", "accessURL", "outputPortType", "productID", "author", "authority",
        "key", "partition_key", "tokenizer", "name", "description", "specification", "format",
        "legalName", "email", "secretRef", "password_env", "secretArn",
    ],
)  # fmt: skip
def test_standard_and_reference_names_are_not_secret_values(name: str) -> None:
    from fluid_build.providers.opds.opds import is_secret_key

    assert not is_secret_key(name)


def test_the_standard_odps_keys_survive_the_pass() -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {
        "authenticationMethod": "OAuth",
        "accessURL": "s3://b/k",
        "outputPortType": "file",
        "productID": "demo.p",
        "specsURL": "https://h/spec",
        "documentationURL": "https://h/docs",
    }
    assert sanitize(node) == node


@pytest.mark.parametrize(
    ("node", "kept"),
    [
        ({"secretRef": "flink-storage"}, True),  # pragma: allowlist secret
        ({"secretRefs": ["flink-storage", "db.creds"]}, True),
        ({"password_env": "DB_PASSWORD"}, True),  # pragma: allowlist secret
        ({"secretArn": _ARN}, True),
        ({"secretRef": "vault://kv/path#field"}, True),  # pragma: allowlist secret
        ({"secretRef": "file:///run/secrets/db"}, True),  # pragma: allowlist secret
        ({"secretRef": "{{ env.DB_PASSWORD }}"}, True),
        ({"secretRef": _SECRET}, False),
        ({"password_env": _SECRET}, False),
        ({"secretArn": _SECRET}, False),
        ({"token_name": _SECRET}, False),
        ({"secretRef": f"postgres://u:{_SECRET}@h/db"}, False),
    ],
)
def test_a_reference_key_stays_only_for_a_reference(node: Dict[str, Any], kept: bool) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert (sanitize(node) == node) is kept


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        (f"vault://kv/x?foo={_SECRET}", False),
        (f"vault://kv/x#{_SECRET}a=b", False),
        (f"https://h/p?sig={_SECRET}", False),
        (f"vault://h/p;jsessionid={_SECRET}", False),
        (f"vault://u:{_SECRET}@h/p", False),
        ("vault://kv/x#a=b", False),
        ("vault://kv/x#a/b", False),
        ("vault://kv/x#a&b", False),
        ("vault://kv/path#field", True),
        ("file:///run/secrets/db", True),
        # A bare field name is a selector, so a secret written as one is kept as one.
        ("vault://kv/x#" + _SECRET, True),
    ],
)
def test_a_uri_is_a_reference_only_when_it_carries_no_credential(value: str, kept: bool) -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {"secretRef": value}
    assert (sanitize(node) == node) is kept


@pytest.mark.parametrize(
    ("node", "kept"),
    [
        ({"auth_type": "basic"}, True),
        ({"pass_rate": 0.97}, True),
        ({"auth_required": True}, True),
        ({"secrets_policy": "rotate"}, True),  # pragma: allowlist secret
        # a block or a list under a key that describes a secret is no label
        ({"token_source": {"inline": _SECRET}}, False),
        ({"auth_type": ["basic", "svc", _SECRET]}, False),
        ({"auth_provider": {"refresh": _SECRET}}, False),
        ({"auth_required": [{"note": _SECRET}]}, False),
    ],
)
def test_a_key_that_describes_a_secret_holds_a_label_never_a_block(
    node: Dict[str, Any], kept: bool
) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert (sanitize(node) == node) is kept


def test_a_dict_key_that_is_a_url_with_a_password_is_dropped() -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {"labels": {f"postgres://u:{_SECRET}@h/db": "x", "team": "y"}}
    assert sanitize(node) == {"labels": {"team": "y"}}


def test_an_expose_id_that_would_change_is_named_by_position() -> None:
    contract = _fixture_contract()
    contract["exposes"][1]["exposeId"] = f"https://h/p;x={_SECRET}"
    document = _export(contract)["artifacts"]
    assert list(document["product"]["dataAccess"]) == ["default", "port2"]
    assert _SECRET not in json.dumps(document)


# The export does not depend on the environment that runs it, and drops what it must.

_ENV_CASES = [
    "POSTGRES_PASSWORD=postgres",
    "MYSQL_ROOT_PASSWORD=admin",
    "AWS_SECRET_ACCESS_KEY=test",
]


def _register_environment_like_the_cli(monkeypatch: pytest.MonkeyPatch, assignment: str) -> None:
    from fluid_build.observability import secret_redactor

    name, _, value = assignment.partition("=")
    monkeypatch.setenv(name, value)
    secret_redactor.register_secrets_from_environ({name: value})


@pytest.mark.parametrize("assignment", _ENV_CASES)
def test_the_export_does_not_depend_on_the_credentials_the_environment_holds(
    monkeypatch: pytest.MonkeyPatch, assignment: str
) -> None:
    from fluid_build.observability import secret_redactor

    contract = _fixture_contract()
    contract["name"] = "admin orders"
    contract["description"] = {"purpose": "A postgres test table for admin use."}
    contract["exposes"][0]["description"] = "test postgres admin"
    plain = _export(contract)["artifacts"]
    try:
        _register_environment_like_the_cli(monkeypatch, assignment)
        held = _export(contract)["artifacts"]
        assert held["product"]["details"]["en"]["name"] == "admin orders"
    finally:
        secret_redactor.forget_known_secrets()
    for document in (plain, held):  # the creation date is the only thing that is not fixed
        document["product"]["details"]["en"].pop("created", None)
        document["product"]["details"]["en"].pop("updated", None)
    assert held == plain
    assert "test postgres admin" in json.dumps(held)


@pytest.mark.parametrize(
    "args",
    [
        ["--port", 5432, "--password", _SECRET],
        ["--client_secret", _SECRET],
        ["--api_key", _SECRET],
        ["--pwd", _SECRET],
        ["--passwd", _SECRET],
        ["--auth", _SECRET],
        ["-P", _SECRET],
        ["/p:" + _SECRET],
        ["--password=" + _SECRET],
        ["sh", "-c", "psql --password " + _SECRET],
        ["mysql -h h --password " + _SECRET + " sales"],
        ["mysql -h h --password 'unterminated " + _SECRET],
    ],
)
def test_a_secret_in_an_argument_list_or_a_command_string_is_left_out(args: List[Any]) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"args": args}))


def test_ordinary_lists_and_flags_stay() -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {
        "tags": ["primary-key", "customers", "pii"],
        "args": ["--host", "h", "--port", 5432, "--verbose", "/usr/bin/psql", "/etc/passwd"],
    }
    assert sanitize(node)["tags"] == node["tags"]
    assert sanitize(node)["args"][:6] == node["args"][:6]


@pytest.mark.parametrize(
    "node",
    [
        {"Name": "DB_PASSWORD", "Value": _SECRET},
        {"Key": "DB_PASSWORD", "Value": _SECRET},
        {"ParameterKey": "DbPassword", "ParameterValue": _SECRET},
        {"name": "DB_PASSWORD", "default": _SECRET},
    ],
)
def test_name_value_pairs_in_other_spellings_are_dropped(node: Dict[str, Any]) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"env": [node]}))


@pytest.mark.parametrize(
    "text",
    [
        f"Driver={{X}};Server=h;Uid=u;Pwd={_SECRET};",
        f"//u:{_SECRET}@h:5432/db",
        f"see https://admin:hunter {_SECRET}@db.internal/sales now",
        f"https://h/x%253Fpassword={_SECRET}",
        f"https://h/x%2523{_SECRET}",
        f"https://h/p%2540{_SECRET}",
    ],
)
def test_more_credential_shapes_are_dropped(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


def test_a_dropped_string_is_logged_with_its_path_and_not_its_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fluid_build.providers.opds.opds import sanitize

    with caplog.at_level(logging.WARNING):
        sanitize({"details": {"note": f"Password: {_SECRET} in Vault"}})
        sanitize({"x-fluid": {"labels": {f"postgres://u:{_SECRET}@h/db": "x"}}})
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "in details" in messages and "in x-fluid" in messages
    # Only the section is named: never the value, and never a key, which can be the secret.
    assert _SECRET not in messages and "note" not in messages and "postgres" not in messages


def test_a_large_string_is_scrubbed_in_time_that_grows_with_its_length() -> None:
    import time

    from fluid_build.providers.opds.opds import sanitize

    def cpu_seconds(text: str) -> float:
        # CPU time: a loaded machine slows the wall clock, not this
        started = time.process_time()
        sanitize({"note": text})
        return time.process_time() - started

    small = cpu_seconds("a:" * 10_000)
    large = cpu_seconds("a:" * 40_000)
    # Four times the text takes about four times as long when the work is linear and about sixteen
    # times as long when it is quadratic. The floor keeps timer noise on a fast machine out of it.
    assert large < 8 * max(small, 0.05), (small, large)


def test_the_northwind_lab_contract_keeps_its_description() -> None:
    """Prose with an apostrophe and a ``/path`` is not a shell line, and is not dropped."""
    path = REPO_ROOT / "docs/lab/2026-12-northwind/customer_subscriptions/contract.fluid.yaml"
    contract = _load(path)
    document = _export(contract)["artifacts"]["product"]
    from fluid_build.providers.opds.opds import _description_text

    expected = _description_text(contract["description"])
    assert expected
    assert document["details"]["en"]["description"] == expected


@pytest.mark.parametrize(
    "text",
    [
        "Read the product's notes at /docs/readme.",
        "The expose's greeting, see /docs/greeting",
        "It isn't -x or /y",
    ],
)
def test_prose_that_does_not_parse_as_a_shell_line_is_kept(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert sanitize({"note": text}) == {"note": text}


def test_an_expose_description_with_a_greeting_exports_and_validates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["description"] = "The expose's greeting, see /docs/greeting"
    rc, out = _run_cli(tmp_path, contract)
    assert rc == 0
    access = json.loads(out.read_text())["product"]["dataAccess"]["default"]
    assert access["description"] == {"en": "The expose's greeting, see /docs/greeting"}


def test_a_url_in_free_text_is_cut_and_the_text_kept() -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["description"] = f"Read it at https://u:{_SECRET}@h/docs"
    document = _export(contract)["artifacts"]
    assert document["product"]["dataAccess"]["default"]["description"] == {
        "en": "Read it at https://h/docs"
    }
    assert _SECRET not in json.dumps(document)


def test_an_expose_whose_only_description_is_unclean_still_validates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _fixture_contract()
    contract["exposes"][0]["description"] = f"see https://admin:hunter {_SECRET}@db.internal/sales"
    rendered = _export(contract)
    assert rendered["validation"] == {"valid": True, "errors": []}
    access = rendered["artifacts"]["product"]["dataAccess"]["default"]
    assert "description" not in access
    rc, out = _run_cli(tmp_path, contract)
    assert rc == 0
    assert _SECRET not in out.read_text()


@pytest.mark.parametrize(
    "value",
    [
        ["mysql", f"-p{_SECRET}"],
        f"mysql -p{_SECRET} db",
        ["curl", "-u", f"user:{_SECRET}"],
        f"curl -u user:{_SECRET} https://h",
        f"curl --user=user:{_SECRET} https://h",
        f"PGPASSWORD={_SECRET} psql",
        f"MYSQL_PWD={_SECRET} mysql",
        f"export PGPASSWORD={_SECRET}",
        f"(//u:{_SECRET}@h/db)",
        f"url=//u:{_SECRET}@h/db",
        f"x,//u:{_SECRET}@h/db",
        f'"//u:{_SECRET}@h/db"',
    ],
)
def test_more_command_line_and_scheme_relative_shapes_are_dropped(value: Any) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": value}))


@pytest.mark.parametrize(
    "text",
    [
        f'it\'s -x "--password" {_SECRET}',
        f"it's mysql -h db '-p{_SECRET}'",
        f"the team's -u root '--password' {_SECRET}",
        f"it's mysql -h db --password '{_SECRET}",
        f"it's sshpass -p '{_SECRET}",
    ],
)
def test_a_quoted_flag_or_an_apostrophe_cannot_hide_a_secret_in_prose(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


# CI runners are about 3x slower than a laptop. The bound only catches a catastrophic
# slowdown; the punctuation-run test below is what guards the quadratic case.
_SMOKE_BOUND_SECONDS = 60.0


def test_shlex_is_not_read_above_its_limit_and_is_read_below_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shlex

    from fluid_build.providers.opds import opds

    calls: List[str] = []
    real = shlex.split

    def counting(text: str, *args: Any, **kwargs: Any) -> List[str]:
        calls.append(text)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(shlex, "split", counting)
    opds.sanitize({"note": "it's -x \"a' " * 100_000})
    assert calls == []
    # ``-p`` is a secret flag to the command reading only: the shared redactor leaves it, so
    # this text reaches shlex
    opds.sanitize({"note": "mysql -h db -p x"})
    assert calls == ["mysql -h db -p x"]


def test_a_megabyte_of_quote_dense_text_is_scrubbed_without_backtracking() -> None:
    import time

    from fluid_build.providers.opds.opds import sanitize

    started = time.monotonic()
    sanitize({"note": "it's -x \"a' " * 100_000})
    assert time.monotonic() - started < _SMOKE_BOUND_SECONDS


@pytest.mark.parametrize(
    "text",
    [
        f"https://h/x%2525253Fpassword={_SECRET}",
        f"see http:/u:{_SECRET}@h/db",
        f"see :/u:{_SECRET}@h",
        f"see a//u:{_SECRET}@h",
    ],
)
def test_more_encodings_and_misplaced_slashes_are_dropped(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


def test_a_real_url_in_prose_is_not_taken_for_a_misplaced_one() -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {"note": "docs at https://h/docs and https://h/a//b"}
    assert sanitize(node) == node


def test_a_port_given_to_a_flag_is_kept() -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {"args": ["--host", "h", "--port", "5432", "-u", "reader"]}
    assert sanitize(node) == node


@pytest.mark.parametrize(
    "pair",
    [
        {"OptionName": "Password", "Value": _SECRET},
        {"variable": "DB_PASSWORD", "value": _SECRET},
        {"label": "password", "value": _SECRET},
        {"name": "DB_PASSWORD", "val": _SECRET},
    ],
)
def test_more_name_value_spellings_are_dropped(pair: Dict[str, Any]) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"env": [pair]}))


@pytest.mark.parametrize("depth", [1, 2, 3, 4, 5, 6])
def test_a_question_mark_encoded_to_any_depth_fails_closed(depth: int) -> None:
    from urllib.parse import quote

    from fluid_build.providers.opds.opds import safe_url

    mark = "?"
    for _ in range(depth):
        mark = quote(mark, safe="")
    url = f"https://h/x{mark}password={_SECRET}"
    assert safe_url(url) is None
    contract = _fixture_contract()
    contract["description"] = f"see {url}"
    contract["exposes"][0]["description"] = f"see {url}"
    assert _SECRET not in json.dumps(_export(contract)["artifacts"])


def test_a_megabyte_of_text_is_scrubbed_without_backtracking() -> None:
    import time

    from fluid_build.providers.opds.opds import sanitize

    for text in ("a" * 1_000_000, "a:" * 500_000, ("https://" + "a" * 60 + " ") * 12_000):
        started = time.monotonic()
        sanitize({"note": text})
        assert time.monotonic() - started < _SMOKE_BOUND_SECONDS


def test_a_consumes_entry_without_an_id_logs_a_count_and_not_its_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    contract = _fixture_contract()
    contract["consumes"] = [{f"secret_key_{_SECRET}": "x"}]
    with caplog.at_level(logging.WARNING):
        _export(contract)
    assert _SECRET not in " ".join(r.getMessage() for r in caplog.records)


def test_the_export_logs_no_contract_text(caplog: pytest.LogCaptureFixture) -> None:
    contract = _fixture_contract()
    contract["id"] = f"demo.{_SECRET}_v1"
    contract["exposes"][0]["contract"]["dq"]["rules"].append(
        {"id": f"id-{_SECRET}", "type": f"type-{_SECRET}", "severity": "error"}
    )
    with caplog.at_level(logging.DEBUG):
        _export(contract)
    logged = " ".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert _SECRET not in logged


def test_a_name_value_pair_and_an_argv_secret_are_dropped() -> None:
    from fluid_build.providers.opds.opds import sanitize

    node = {
        "env": [
            {"name": "DB_PASSWORD", "value": _SECRET},
            {"name": "DB_PASSWORD", "value": "{{ env.DB_PASSWORD }}"},
            {"name": "REGION", "value": "eu"},
        ],
        "args": ["--host", "h", "--password", _SECRET, "--api-key=" + _SECRET, "--verbose"],
    }
    assert sanitize(node) == {
        "env": [
            {"name": "DB_PASSWORD", "value": "{{ env.DB_PASSWORD }}"},
            {"name": "REGION", "value": "eu"},
        ],
        "args": ["--host", "h", "--verbose"],
    }


def test_an_unquoted_yaml_date_is_read_as_a_date() -> None:
    import datetime

    contract = _fixture_contract()
    contract["metadata"]["created_at"] = datetime.date(2024, 1, 2)
    contract["metadata"]["updated_at"] = datetime.datetime(2024, 3, 4, 5, 6)
    details = _export(contract)["artifacts"]["product"]["details"]["en"]
    assert (details["created"], details["updated"]) == ("2024-01-02", "2024-03-04")


def test_a_required_field_the_redactor_would_change_fails_the_export_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _fixture_contract()
    contract["name"] = f"password={_SECRET}"
    rc, out = _run_cli(tmp_path, contract)
    assert rc == 1
    assert _SECRET not in out.read_text()
    assert "does not conform" in capsys.readouterr().err


def _planted_contract() -> Dict[str, Any]:
    url = f"https://u:{_SECRET}@h/x"
    contract = _fixture_contract()
    contract["description"] = {"purpose": f"see {url}", "usage": f"Password={_SECRET};"}
    contract["metadata"].update(
        {
            "value_proposition": url,
            "tags": [url],
            "owner": {"team": "t", "name": url, "description": url, "email": "a@example.com"},
            "sla": {
                "availability": {"target": 99.9},
                "alerting": {"webhook": f"{url}?token={_SECRET}", "routing_key": _SECRET},
            },
        }
    )
    contract["secrets"] = {"db": _SECRET}
    contract["connection"] = {"pass": _SECRET}
    props = {
        "connection_string": f"Server=h;User Id=u;Password={_SECRET};",
        "dsn": f"host=h user=u password={_SECRET}",
        "azure": f"DefaultEndpointsProtocol=https;AccountName=a;AccountKey={_SECRET};",
        "env": [{"name": "DB_PASSWORD", "value": _SECRET}],
        "args": ["--password", _SECRET],
        "headers": {"Authorization": f"Bearer {_SECRET}"},
        "secretRef": _SECRET,
        "secretArn": _SECRET,
    }
    contract["builds"] = [
        {
            "id": "b",
            "properties": props,
            "execution": {"sla": {"pagerduty": {"integration_key": _SECRET}}},
        }
    ]
    locations: List[Any] = [
        url,
        f"https://api.example.com?user=me@example.com&api_key={_SECRET}",
        f"https://h/v1/{_TOKEN_GHP}/x",
        f"https://h/{_TOKEN_AKIA}/x",
        f"https://hooks.slack.com/services/T0/B0/{_SECRET * 3}",
        f"https://discord.com/api/webhooks/1234567890/{_SECRET * 4}",
        f"https://h/x%3Fpassword={_SECRET}",
        {
            "url": url,
            "dsn": url,
            "password": _SECRET,
            "api_key": _SECRET,
            "query": f"sv=1&sig={_SECRET}",
        },
    ]
    contract["exposes"] = [
        {
            "exposeId": f"e{i}",
            "kind": "table",
            "description": url if i == 0 else None,
            "binding": {"platform": "rest", "location": loc},
            "contract": {
                "dq": {
                    "rules": [
                        {
                            "id": "r",
                            "type": "completeness",
                            "severity": "error",
                            "description": url,
                            "params": {"password": _SECRET},
                        }
                    ]
                }
            },
        }
        for i, loc in enumerate(locations)
    ]
    for expose in contract["exposes"]:
        if expose["description"] is None:
            del expose["description"]
    return contract


def test_one_secret_planted_in_every_field_kind_is_nowhere_in_the_written_file(
    tmp_path: Path,
) -> None:
    _, out = _run_cli(tmp_path, _planted_contract())
    text = out.read_text(encoding="utf-8")
    assert "product" in text
    assert _SECRET not in text
    assert _TOKEN_GHP not in text and _TOKEN_AKIA not in text


def test_the_key_value_rule_of_the_shared_redactor_catches_a_connection_string() -> None:
    from fluid_build.observability.secret_redactor import redact_secret_text

    for text in (
        f"Server=h;User Id=u;Password={_SECRET};",
        f"host=h user=u password={_SECRET}",
        f"DefaultEndpointsProtocol=https;AccountName=a;AccountKey={_SECRET};",
    ):
        assert _SECRET not in redact_secret_text(text), text


def test_a_url_in_details_and_the_data_holder_is_cut_to_scheme_host_port_and_path() -> None:
    contract = _fixture_contract()
    contract["metadata"]["value_proposition"] = "docs at https://h:8443/d?x=1."
    contract["metadata"]["owner"]["name"] = "https://h/o?t=1"
    contract["metadata"]["owner"]["organization"] = "Retention Analytics Ltd"
    product = _export(contract)["artifacts"]["product"]
    assert product["details"]["en"]["valueProposition"] == "docs at https://h:8443/d."
    assert product["dataHolder"]["en"]["contactName"] == "https://h/o"
    assert product["x-fluid"]["owner"]["name"] == "https://h/o"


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


@pytest.mark.parametrize(
    "text",
    [
        f"Use `--password {_SECRET}` to connect",
        f"pass `-p` {_SECRET}",
        f"connect (--password {_SECRET})",
        f"[--password {_SECRET}]",
        f"{{--password {_SECRET}}}",
        f"<--password {_SECRET}>",
        f"**--password** {_SECRET}",
        f"see:--password {_SECRET}",
        f"x,--password {_SECRET}",
        f"x;--password {_SECRET}",
        f"x=--password {_SECRET}",
        f"x|--password {_SECRET}",
        "it's '\"--password\"' " + _SECRET,
        'it\'s ""--password ' + _SECRET,
    ],
)
def test_a_flag_wrapped_in_markdown_or_punctuation_cannot_hide_a_secret(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


@pytest.mark.parametrize(
    "text",
    [
        f"a///u:{_SECRET}@h",
        f"-//u:{_SECRET}@h",
        f".//u:{_SECRET}@h",
        f"+//u:{_SECRET}@h",
        f"1http:/u:{_SECRET}@h",
        f"/http:/u:{_SECRET}@h",
        f"(:/u:{_SECRET}@h)",
        f'":/u:{_SECRET}@h"',
        f"(db):/u:{_SECRET}@h",
        f"1:/u:{_SECRET}@h/db",
        f"see: /u:{_SECRET}@h/db",
        f"https:/ /u:{_SECRET}@h",
        f"https:///u:{_SECRET}@h",
        f"mailto:name:{_SECRET}@host",
    ],
)
def test_userinfo_behind_misplaced_slashes_is_dropped(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


@pytest.mark.parametrize(
    "text",
    ["mailto:name@host", "Contact: team@example.com", "see https://h/docs"],
)
def test_plain_addresses_stay(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert sanitize({"note": text}) == {"note": text}


@pytest.mark.parametrize("text", ["postgres:///db", "file:///x", "https:///p"])
def test_an_empty_authority_is_still_left_out(text: str) -> None:
    from fluid_build.providers.opds import opds

    assert opds.sanitize({"note": text}) is opds._DROP


@pytest.mark.parametrize(
    "text",
    [
        "repo/img:tag@sha256:0123abcd",
        "docker pull ghcr.io/org/img:1.0@sha256:abcd",
        "Refresh 06:00@UTC",
        "time 12:30@site",
        "Meet at 10:00@HQ",
        "[the team](mailto:team@example.com)",
        "<mailto:team@example.com>",
        "(mailto:team@example.com)",
        '"mailto:team@example.com"',
        "[team@example.com](mailto:team@example.com)",
    ],
)
def test_pinned_images_clock_times_and_wrapped_addresses_are_kept(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert sanitize({"note": text}) == {"note": text}


@pytest.mark.parametrize(
    "text",
    [
        "12345:987654@db.example.com",
        f"u:{_SECRET}@h",
        f"(mailto:u:{_SECRET}@h)",
        f"<mailto:u:{_SECRET}@h>",
        f"[x](mailto:u:{_SECRET}@h)",
    ],
)
def test_a_numeric_credential_and_a_wrapped_mailto_password_are_still_dropped(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))
    assert sanitize({"note": text}) != {"note": text}


def test_a_digest_pinned_image_survives_the_export() -> None:
    image = "ghcr.io/acme/forge-flink:1.4@sha256:" + "ab12" * 16
    contract = _fixture_contract()
    contract["labels"] = {"image": image}
    document = _export(contract)["artifacts"]
    assert image in json.dumps(document["product"]["x-fluid"])


_ADMIN = "admin"  # pragma: allowlist secret
_AFTER = " " + _SECRET


@pytest.mark.parametrize(
    "lead",
    [
        "x&--password",
        "x.--password",
        "x)--password",
        "x]--password",
        "x>--password",
        "x\\--password",
        "x+--password",
        "x~--password",
        "x!--password",
        "x#--password",
        "x @--password",
        "x ^--password",
        "x ?--password",
        "x %--password",
        "x _--password",
        "x ---password",
        "\u00ab--password\u00bb",
        "x \u200b--password",
        "x \u2014--password",
    ],
)
def test_a_flag_after_any_punctuation_cannot_hide_a_secret(lead: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": lead + _AFTER}))


@pytest.mark.parametrize(
    "text",
    [
        "ratio: 3:1",
        "git@github.com:org/repo.git",
        "`--verbose`",
        "(--dry-run)",
        "[link](https://example.com/x)",
        "ssh user@host:22",
        "see https://example.com/docs",
        "well-known",
        "e-mail",
        "snake_case",
    ],
)
def test_ordinary_text_next_to_punctuation_stays(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert sanitize({"note": text}) == {"note": text}


def test_the_export_does_not_depend_on_mysql_pwd_and_other_secret_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.observability import secret_redactor

    def corpus() -> List[Dict[str, Any]]:
        documents = []
        for path in EXAMPLES:
            document = _export(_load(path))["artifacts"]
            details = document["product"]["details"]
            for block in details.values():
                block.pop("created", None)
                block.pop("updated", None)
            documents.append(document)
        return documents

    plain = corpus()
    values = {"MYSQL_PWD": _ADMIN, "POSTGRES_PASSWORD": _ADMIN, "MYSQL_ROOT_PASSWORD": _ADMIN}
    try:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        secret_redactor.register_secrets_from_environ(values)
        held = corpus()
    finally:
        secret_redactor.forget_known_secrets()
    assert held == plain


_PUNCTUATION_FORMS = (
    "x{c}--password " + _SECRET,
    "x {c}--password " + _SECRET,
    "x{c}-p " + _SECRET,
    "x {c}-p " + _SECRET,
)


@pytest.mark.parametrize("char", list(string.punctuation))
@pytest.mark.parametrize("form", _PUNCTUATION_FORMS)
def test_any_ascii_punctuation_before_a_flag_cannot_hide_a_secret(char: str, form: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": form.replace("{c}", char)}))


@pytest.mark.parametrize(
    "text",
    [
        "<code>--password " + _SECRET + "</code>",
        "<b>--password</b> " + _SECRET,
        "~~--password~~ " + _SECRET,
        "[x](--password " + _SECRET + ")",
        "x/--password " + _SECRET,
        "x.--password " + _SECRET,
        'x"--password ' + _SECRET,
        "x!--password " + _SECRET,
        "_--password_ " + _SECRET,
    ],
)
def test_a_flag_in_markup_cannot_hide_a_secret(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


@pytest.mark.parametrize("fill", ["!", "-"])
def test_a_long_run_of_punctuation_in_a_word_is_scrubbed_in_linear_time(fill: str) -> None:
    import time

    from fluid_build.providers.opds.opds import sanitize

    started = time.monotonic()
    sanitize({"note": "see /usr a" + fill * 200_000 + "a"})
    assert time.monotonic() - started < _SMOKE_BOUND_SECONDS


#: Far above the linear cost of this input (about 0.2 s here, under a second on a slow CI
#: runner) and far below the quadratic cost it had (about 30 s here at 600 KB).
_LINEAR_BOUND_SECONDS = 5.0


def test_text_with_many_schemes_and_no_at_sign_is_scrubbed_in_linear_time() -> None:
    import time

    from fluid_build.providers.opds.opds import sanitize

    started = time.monotonic()
    sanitize({"note": "://" * 200_000})
    assert time.monotonic() - started < _LINEAR_BOUND_SECONDS


@pytest.mark.parametrize(
    ("text", "holds"),
    [
        ("https://u:p@h/db", True),
        ("see https://h/x and mail me@example.com", True),
        ("see me@example.com and https://h/x", False),
        ("https://h/x", False),
        ("://@", True),
        (":/@", False),
        ("", False),
    ],
)
def test_the_at_sign_check_answers_what_the_regex_did(text: str, holds: bool) -> None:
    import re

    from fluid_build.providers.opds.opds import _at_after_a_scheme

    assert _at_after_a_scheme(text) is holds
    assert bool(re.search(r"://.*@", text, re.DOTALL)) is holds


def test_a_run_of_dashes_is_one_word() -> None:
    """Only the first dash of a run may start a ``--x`` break. Without that (the
    ``(?<!-)``), every dash in the run is a break point and the split is quadratic."""
    from fluid_build.providers.opds.opds import _WORD_BREAK

    pieces = [piece for piece in _WORD_BREAK.split("x " + "-" * 1_000 + "a") if piece]
    assert pieces == ["x", "-" * 1_000 + "a"]


@pytest.mark.parametrize(
    "text",
    [
        "see https://auth.example.com for details",
        "go to https://token.example.com now",
        "Reset at https://password.example.com today",
        "C:/Users/x",
        "/etc/passwd",
    ],
)
def test_a_url_with_a_key_word_in_its_host_is_kept(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert sanitize({"note": text}) == {"note": text}


@pytest.mark.parametrize("text", [f"x//p:{_SECRET}zQ9v", f"x:/p:{_SECRET}zQ9v"])
def test_a_flag_after_a_slash_that_does_not_end_a_scheme_is_dropped(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))
    contract = _fixture_contract()
    contract["description"]["purpose"] = text
    contract["exposes"][0]["description"] = text
    assert _SECRET not in _dump(_export(contract)["artifacts"])


@pytest.mark.parametrize(
    "text",
    [f"admin:{_SECRET}@sha1:5432", f"connect admin:{_SECRET}@sha256:5432/db"],
)
def test_a_password_before_something_that_looks_like_a_digest_is_dropped(text: str) -> None:
    from fluid_build.providers.opds.opds import sanitize

    assert _SECRET not in _dump(sanitize({"note": text}))


@pytest.mark.parametrize("sep", ["|", "/", "(", "[", ":"])
@pytest.mark.parametrize("layer", ["console", "global", "log filter", "snowflake", "local"])
def test_a_registered_value_before_a_key_word_does_not_hide_that_key(layer: str, sep: str) -> None:
    from fluid_build.observability import secret_redactor
    from tests.providers.test_redaction_layers_connection_keys import LAYERS

    try:
        secret_redactor.register_secret("prod", credential_key=True)
        out = LAYERS[layer](f'prod=1{sep}password="Hx7Qp2Lz9Vw4 x" end')
    finally:
        secret_redactor.forget_known_secrets()
    assert "Hx7Qp2Lz9Vw4" not in out, out
