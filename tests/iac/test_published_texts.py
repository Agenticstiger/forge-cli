# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No description, label or tag that a module publishes holds a credential.

A description is published with the credential masked; a label or a tag that holds one is refused.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build._schema_versions import order_key
from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError, resolve_env_templates_in_contract
from fluid_build.cli.generate_iac import native_actions
from fluid_build.engine import _isolated_environment
from fluid_build.iac import published_texts as texts
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.providers import databricks
from fluid_build.iac.registry import get_iac_plugin
from fluid_build.observability import secret_redactor as redactor
from fluid_build.util import env_templates

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.published_texts")
ROOT = Path(__file__).resolve().parents[2]
#: Letters and digits only: a cloud's label alphabet leaves it as it is.
PASSWORD = "plumorchard4471"  # pragma: allowlist secret
URL = f"https://ann:{PASSWORD}@db.garden.test/raw"
WEBHOOK = "https://hooks.slack.com/services/" + "T00000000/B00000000/" + PASSWORD
TARGETS = {
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "GARDEN", "schema": "RAW", "table": "READINGS"},
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {
            "project": "garden-test",
            "dataset": "raw",
            "table": "readings",
            "region": "EU",
        },
    },
    "aws": {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "database": "raw",
            "table": "readings",
            "bucket": "garden-readings",
            "path": "raw/readings/",
            "region": "eu-central-1",
        },
    },
    "databricks": {
        "platform": "databricks",
        "format": "delta_table",
        "location": {
            "database": "garden",
            "schema": "raw",
            "table": "readings",
        },
    },
}
CLOUD = pytest.mark.parametrize("cloud", sorted(TARGETS))


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")
    texts._warn_once.cache_clear()
    before = dict(env_templates._FILLED)
    yield
    env_templates._FILLED.clear()
    env_templates._FILLED.update(before)


def _contract(cloud: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.readings",
        "name": "Readings",
        "description": "What the beds report",
        "domain": "garden",
        "labels": {"stage": "test"},
        "tags": ["beds"],
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "labels": {"cost_center": "g-12"},
                "tags": ["daily"],
                "binding": copy.deepcopy(TARGETS[cloud]),
                "contract": {
                    "schema": [
                        {"name": "bed_id", "type": "string", "description": "The bed"},
                        {"name": "wet", "type": "integer"},
                    ]
                },
                "semantics": {
                    "name": "readings",
                    "entities": [{"name": "bed", "type": "primary", "expr": "bed_id"}],
                    "dimensions": [{"name": "bed_name", "type": "categorical", "expr": "bed_id"}],
                    "measures": [{"name": "water", "agg": "sum", "expr": "wet"}],
                    "metrics": [{"name": "all_water", "type": "simple", "measure": "water"}],
                },
            }
        ],
    }


def _module(cloud: str, contract: Dict[str, Any]) -> str:
    plugin = get_iac_plugin(cloud)
    return json.dumps([plugin.emit(contract, []), plugin.emit_data(contract, [])], default=str)


def _put(contract: Dict[str, Any], path: Tuple[str, ...], value: Any) -> Dict[str, Any]:
    """``contract`` with ``value`` at ``path``; ``[]`` is the first item, ``{}`` a key ``note``."""
    out = copy.deepcopy(contract)
    node: Any = out
    for part, following in zip(path, (*path[1:], None), strict=True):
        fresh: Any = value if following is None else [] if following == "[]" else {}
        if part == "[]":
            if not node:
                node.append(fresh)
            elif following is None:
                node[0] = fresh
            node = node[0]
            continue
        key = "note" if part == "{}" else part
        if following is None or not isinstance(node.get(key), type(fresh)):
            node[key] = fresh
        node = node[key]
    return out


def _schema_text_fields() -> List[Tuple[str, ...]]:
    """Each field of the newest shipped schema that takes any text, less what a build runs with
    and what names a place (``binding``)."""
    newest = max(
        (ROOT / "fluid_build" / "schemas").glob("fluid-schema-0.*.json"),
        key=lambda p: order_key(p.stem.removeprefix("fluid-schema-")) or (),
    )
    schema = json.loads(newest.read_text("utf-8"))
    found = set()

    def look(node: Any, path: Tuple[str, ...], seen: Tuple[str, ...]) -> None:
        if not isinstance(node, dict) or len(path) > 9:
            return
        ref = node.get("$ref")
        if ref:
            if ref in seen:
                return
            there: Any = schema
            for part in ref.lstrip("#/").split("/"):
                there = there[part]
            look(there, path, (*seen, ref))
        if node.get("type") == "string" and not {"enum", "const", "pattern", "format"} & set(node):
            found.add(path)
        for name, item in (node.get("properties") or {}).items():
            if name not in ("builds", "build", "binding", "orchestration", "environments"):
                look(item, (*path, name), seen)
        for several in ("allOf", "anyOf", "oneOf"):
            for item in node.get(several) or []:
                look(item, path, seen)
        look(node.get("items"), (*path, "[]"), seen)
        look(node.get("additionalProperties"), (*path, "{}"), seen)

    look(schema, (), ())
    return sorted(found - {()})


#: Fields that are no text for people: a name, a person or an expression the module needs as it
#: is. A text of this test there is the name of a column, not a credential.
STRUCTURE = {"name", "expr", "expression", "filter", "where", "sql", "id", "numerator"}
STRUCTURE |= {"denominator", "measure", "column", "columns", "principal", "query"}
STRUCTURE |= {"readers", "writers"}
#: Texts this contract cannot carry alone: a row filter is refused without its principal.
NOT_ALONE = {"exposes.[].policy.authz.rowFilters.[].description"}


@CLOUD
def test_no_text_field_of_the_schema_publishes_a_credential(cloud: str) -> None:
    contract = _contract(cloud)
    checked = 0
    published, unchecked = [], []
    for path in _schema_text_fields():
        field = [part for part in path if part not in ("[]", "{}")][-1]
        if field in STRUCTURE and path != ("name",):
            continue
        try:
            _module(cloud, _put(contract, path, "plain words"))
        except Exception:  # noqa: BLE001 - the field alone makes no whole contract here
            if field in texts.TEXT_FIELDS:
                unchecked.append(".".join(path))
            continue
        checked += 1
        try:
            module = _module(cloud, _put(contract, path, URL))
        except UnsupportedBindingError as exc:
            assert PASSWORD not in f"{exc} {exc.remediation}", path
            continue
        if PASSWORD in module.lower():
            published.append(".".join(path))
    assert published == []
    assert set(unchecked) <= NOT_ALONE
    assert checked > 100


LABEL_PATHS = [
    ("labels", "{}"),
    ("tags", "[]"),
    ("exposes", "[]", "labels", "{}"),
    ("exposes", "[]", "tags", "[]"),
    ("exposes", "[]", "contract", "schema", "[]", "labels", "{}"),
    ("exposes", "[]", "contract", "schema", "[]", "tags", "[]"),
    ("domain",),
    ("metadata", "layer"),
    ("metadata", "owner", "team"),
]


@CLOUD
@pytest.mark.parametrize("path", LABEL_PATHS, ids=".".join)
@pytest.mark.parametrize("value", [URL, WEBHOOK], ids=["url", "webhook"])
def test_a_label_that_holds_a_credential_is_refused(cloud: str, path: Any, value: str) -> None:
    contract = _put(_contract(cloud), path, value)
    with pytest.raises(UnsupportedBindingError) as caught:
        _module(cloud, contract)
    assert caught.value.kind == "credential-in-label"
    assert path[-2 if path[-1] in ("[]", "{}") else -1] in str(caught.value)
    assert PASSWORD not in f"{caught.value} {caught.value.remediation}"

    errors, _warnings = validate_governance(contract)
    assert any(str(caught.value) in error for error in errors)
    assert PASSWORD not in " ".join(errors)


@CLOUD
def test_a_description_is_published_with_the_credential_masked(
    cloud: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = ("exposes", "[]", "contract", "schema", "[]", "description")
    contract = _put(_contract(cloud), path, f"The bed, from {URL}")
    with caplog.at_level(logging.WARNING, logger="fluid.cli"):
        module = _module(cloud, contract)
        _module(cloud, contract)

    assert "The bed, from https://ann:***REDACTED***@db.garden.test/raw" in module
    said = [r.getMessage() for r in caplog.records if "holds a credential" in r.getMessage()]
    assert len(said) == 1
    assert "exposes[0].contract.schema[0].description" in said[0]
    assert PASSWORD not in caplog.text

    _errors, warnings = validate_governance(contract)
    assert any("exposes[0].contract.schema[0].description" in w for w in warnings)


@CLOUD
@pytest.mark.parametrize(
    "path",
    [
        ("description",),
        ("description", "purpose"),
        ("description", "usage"),
        ("metadata", "description"),
        ("exposes", "[]", "description"),
        ("exposes", "[]", "binding", "properties", "comment"),
        ("exposes", "[]", "contract", "schema", "[]", "description"),
    ],
    ids=".".join,
)
def test_what_the_parameter_of_a_link_names_is_masked_in_a_description(
    cloud: str, path: Tuple[str, ...]
) -> None:
    text = f"The beds: https://catalog.garden.test/beds?page=2&subscription-key={PASSWORD} for all"
    contract = _put(_contract(cloud), path, text)
    assert PASSWORD not in _module(cloud, contract)
    (where,) = texts.masked_fields(contract)
    assert where == ".".join(path).replace(".[]", "[0]")

    shown = json.dumps(texts.published_texts(contract))
    assert text.replace(PASSWORD, "***REDACTED***") in shown, "the rest of the text stays"


@pytest.mark.parametrize(
    "text",
    [
        "See https://garden.test/beds?key=opening-hours for the times.",
        "The space https://wiki.garden.test/view?key=BEDS and https://garden.test/task?key=BEDS-123.",
        "The map: https://maps.garden.test/?q=rose+beds&zoom=12&layer=paths",
        "https://garden.test/search?q=watering%20by%20hand&sort=name&page=2",
        "How it is counted: https://garden.test/help#section=wet-beds&view=print",
        "jdbc:hive2://db.garden.test:10000/raw;AuthMech=3;ssl=true",
        "https://garden.test/beds?session=morning&sort_key=bed_id",
        "Two links: https://garden.test/a?id=12 and https://garden.test/b?lang=en; ask the desk.",
        "git@github.com:garden/readings.git, or https://github.com/garden/readings/issues?q=is%3Aopen",
    ],
)
@CLOUD
def test_an_ordinary_link_in_a_description_stays(cloud: str, text: str) -> None:
    for path in (("description",), ("description", "usage"), ("exposes", "[]", "description")):
        contract = _put(_contract(cloud), path, text)
        assert texts.published_texts(contract) is contract
        assert texts.masked_fields(contract) == []


@CLOUD
def test_a_link_in_one_text_does_not_reach_into_the_next(cloud: str) -> None:
    contract = _put(
        _contract(cloud), ("description",), "See https://catalog.garden.test/beds?page=2"
    )
    usage = ("exposes", "[]", "contract", "schema", "[]", "description")
    contract = _put(contract, usage, "Filled by ?mode=slow&key=bed-number; ask the desk")
    assert texts.published_texts(contract) is contract


@CLOUD
def test_a_value_the_contract_holds_as_a_credential_is_found_in_its_words(cloud: str) -> None:
    contract = _contract(cloud)
    contract["builds"] = [{"id": "load", "properties": {"connection": {"password": PASSWORD}}}]
    contract["exposes"][0]["contract"]["schema"][0]["description"] = f"ask for {PASSWORD}"
    assert "ask for ***REDACTED***" in _module(cloud, contract)

    contract["builds"][0]["properties"]["connection"][
        "password"
    ] = "Zq9!x"  # pragma: allowlist secret
    contract["exposes"][0]["contract"]["schema"][0]["description"] = "ask Zq9!x first"
    assert "ask ***REDACTED*** first" in _module(cloud, contract)

    contract["labels"]["note"] = "Zq9!x"
    with pytest.raises(UnsupportedBindingError, match=r"labels\.note"):
        _module(cloud, contract)


@CLOUD
@pytest.mark.parametrize(
    "shape",
    [
        {"passwords": {"admin": PASSWORD}},
        {"tokens": {"prod": PASSWORD}},
        {"password": {"raw": PASSWORD}},
        {"env": [{"key": "DB_PASSWORD", "value": PASSWORD}]},
        {"env": [{"name": "DB_PASSWORD", "value": PASSWORD}]},
    ],
    ids=["passwords", "tokens", "password", "key and value", "name and value"],
)
def test_a_credential_of_a_mapping_is_found_in_the_words(cloud: str, shape: Any) -> None:
    contract = _contract(cloud)
    contract["builds"] = [{"id": "load", "properties": shape}]
    contract["exposes"][0]["contract"]["schema"][0]["description"] = f"ask for {PASSWORD}"
    assert "ask for ***REDACTED***" in _module(cloud, contract)


@CLOUD
def test_a_variable_is_published_as_its_value(cloud: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE", "production-eu")
    monkeypatch.setenv("SOURCE_URL", URL)
    contract = _contract(cloud)
    contract["exposes"][0]["labels"]["stage"] = "{{ env.STAGE }}"
    column = contract["exposes"][0]["contract"]["schema"][0]
    column["description"] = "{{ env.STAGE }}, from {{ env.SOURCE_URL }}"

    module = _module(cloud, resolve_env_templates_in_contract(contract))

    assert "production-eu, from https://ann:***REDACTED***@" in module
    assert module.count("production-eu") >= 2


def test_the_recorded_contract_keeps_the_placeholder_of_a_masked_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_URL", URL)
    contract = _contract("aws")
    contract["description"] = "From {{ env.SOURCE_URL }}"
    plugin = get_iac_plugin("aws")
    (table,) = plugin.emit(resolve_env_templates_in_contract(contract), [])[
        "aws_glue_catalog_table"
    ].values()
    recorded = yaml.safe_load(table["parameters"]["fluid_contract"])
    assert recorded["description"] == "From {{ env.SOURCE_URL }}"
    assert table["description"] == "From https://ann:***REDACTED***@db.garden.test/raw"


@pytest.mark.parametrize(
    "text",
    [
        "password: Winter!2026",
        "Connect with password: Summer.2024",
        "password: Garden,4471",
        "password: Plum;orchard9",
        "api_key: Qzvbnmk.4471xyz",
        "secret: abc.DEF123ghi456",
        "password: plumorchard",
        "password:  Winter!2026 for the beds",
        "Server=db;Password= plumorchard;",
        "Password=plumorchard for the login",
        "Authorization: Bearer abcdefgh.IJKLMNOP1234567890",
        "send Bearer abcd.efgh1234ijkl5678",
        "Bearer AbCdEfGhIjKlMnOpQrStUvWx",
        "jdbc:postgresql://db.garden.test/raw?user=ann&password=plumorchard",
        "password=winter-garden-rose-bed",
        "password: Garden-rose-4471 for the beds",
        "password: Admin_prod_4471 and port 5432",
        "api_key: live_key_v4471 is in use",
        "DB password: Spring_garden_4471 (rotated)",
        "arn:aws:iam::000000000000:role/garden;password=Winter!2026",
        "RoleArn=arn:aws:iam::000000000000:role/g;Password=Orchard4471",
        "arn:aws:s3:::garden/x,secret=Zq4471LmN42",
        "jdbc:redshift:iam://h:5439/db?IamRole=arn:aws:iam::000000000000:role/g&password=Rose4471",
        "password: $ecretRose4471",
        "password=$uperRose4471",
        "pwd=$Orchard4471",
        "password: ${Winter4471}",
        "password: <Winter!2026>",
        "**Password:** Winter!2026",
        "Pass --password Rose4471 to the client",
        "password: ABC-4471 for the beds",
        "password: $UPER4471",
        "The API uses a bearer token: Zx814471secret77Lm for the beds",
        "Bearer token = Zx814471secret77Lm",
        'bearer token: "Zx814471secret77Lm"',
        "bearer token: `Zx814471secret77Lm`",
        "bearer token: Bed-4471 for the beds",
        "Bearer token Zx814471secret77Lm",
        "Basic auth: YW5uOnBsdW1vcmNoYXJkNDQ3MQ==",
        "Authorization: Basic auth YW5uOnBsdW1vcmNoYXJkNDQ3MQ==",
        "password: winter-garden-rose-orchard for the login",
        "user: ann password: orchard host: db.garden.test",
        "Password: Orchard, user ann",
        "password: Plum]orchard4471",
        "API key: Zx814471secret77Lm",
        "The API key: `Zx814471secret77Lm` is for the beds",
        "AWS secret access key: wJalr4471XUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY",
        "Private key = Zx814471secret77Lm",
    ],
)
@CLOUD
def test_a_password_in_a_sentence_is_found(cloud: str, text: str) -> None:
    column = ("exposes", "[]", "contract", "schema", "[]", "description")
    contract = _put(_contract(cloud), column, text)
    published = texts.published_texts(contract)
    shown = published["exposes"][0]["contract"]["schema"][0]["description"]
    assert "***REDACTED***" in shown
    for part in (
        "inter!2026",
        "ummer.2024",
        "4471",
        "orchard",
        "IJKL",
        "efgh1234",
        "GhIjKl",
        "YW5u",
    ):
        assert part not in shown
    label = _put(_contract(cloud), ("labels", "{}"), text)
    assert [refusal.kind for refusal in texts.label_refusals(label)] == ["credential-in-label"]


def test_the_record_holds_no_credential_beside_a_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STAGE", "test")
    contract = _contract("aws")
    contract["description"] = "Bearer token: Zx814471secret77Lm on {{ env.STAGE }}"
    plugin = get_iac_plugin("aws")
    resources = plugin.emit(resolve_env_templates_in_contract(contract), [])
    (table,) = resources["aws_glue_catalog_table"].values()
    assert "secret77Lm" not in json.dumps(resources)
    recorded = yaml.safe_load(table["parameters"]["fluid_contract"])["description"]
    assert "***REDACTED***" in recorded and "test" not in recorded


@pytest.mark.parametrize(
    "words",
    [
        "password: ask the garden team",
        "The token = the number of the bed",
        "password: required",
        "password: <your-password>",
        "password: ********",
        "password: N/A",
        "password=${PG_PASSWORD}",
        "Uses Bearer authentication, or Basic auth.",
        "Send Authorization: Bearer <token>",
        "Uses Bearer Token authentication",
        "Needs a bearer token: ask the garden team",
        "bearer token: <token>",
        "API key: ask the garden team",
        "API key: 32-character string",
        "Access key: bed_id",
        "API key: <your-key>",
        "Account key: bed_id_2024",
        "The API takes a Bearer Token.",
        "OAuth2 Bearer JWT in the header",
        "**Password:** ask the garden team",
        "Password: IAM authentication is used",
        "token: OAuth2 client credentials",
        "password: (ask the team)",
        "password: `ask the team`",  # pragma: allowlist secret
        "Pass the --password flag to the client",
        "Use --token when calling the service",
        "secret=true",
        "contains-secret:false",
        "session_token: UUID of the session",
        "Token: SHA-256 of the card number",
        "Basic authentication https://docs.garden.test/auth2",
        "Uses Bearer token authentication-based access.",
        "Basic auth (username/password) only",
        "Bearer token (RFC6750) is required",
        "secret: projects/garden/secrets/pg/versions/latest",
        "Set the header `X-API-Key: <key>`",
        "The secret of good soil",
        "The secret is at arn:aws:secretsmanager:eu-central-1:000000000000:secret:garden/pg-AbCdEf",
        "https://wiki.garden.test/beds?page=2",
        "arn:aws:iam::000000000000:role/garden",
        "bed@garden.test",
        "sk-garden-readings-daily-summary-v2",
        "BSA_suspicious_activity_reports_2024",
        "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b",  # pragma: allowlist secret
    ],
)
@CLOUD
def test_words_that_only_speak_of_a_credential_stay(cloud: str, words: str) -> None:
    contract = _put(_contract(cloud), ("labels", "{}"), words)
    contract["exposes"][0]["contract"]["schema"][0]["description"] = words
    assert texts.published_texts(contract) is contract
    assert texts.label_refusals(contract) == []


def test_a_short_word_of_the_environment_is_not_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redactor, "_known_secret_set", set())
    monkeypatch.setattr(redactor, "_known_secrets", ())
    redactor.register_secret("test", credential_key=True)
    redactor.register_secret(PASSWORD)
    contract = {**_contract("aws"), "description": f"a test of {PASSWORD}"}
    assert texts.published_texts(contract)["description"] == "a test of ***REDACTED***"


@CLOUD
def test_a_label_that_only_ends_in_pass_is_published(cloud: str) -> None:
    contract = _contract(cloud)
    contract["labels"].update({"season_pass": "gold", "first_pass": "done"})
    contract["labels"].update(
        {"low_pass": "butterworth", "forgot_password": "self-service"}  # pragma: allowlist secret
    )  # pragma: allowlist secret
    contract["labels"].update({"auth": "sso-v2", "author": "jdoe42", "token": "internal"})
    contract["labels"].update(
        {"secret_scope": "garden-prod-2", "key": "bed_id2"}  # pragma: allowlist secret
    )  # pragma: allowlist secret
    contract["labels"]["rotate_password"] = "quarterly"  # pragma: allowlist secret
    contract["exposes"][0]["labels"]["password"] = ""
    assert texts.label_refusals(contract) == []


def test_a_rule_the_data_is_checked_by_is_not_changed() -> None:
    contract = _contract("aws")
    rule = {"type": "regex", "constraint": "^token=[A-Za-z0-9]{8,}$"}
    contract["exposes"][0]["contract"]["schema"][0]["validationRules"] = [rule]
    assert texts.published_texts(contract) is contract


@CLOUD
def test_the_secret_of_another_run_decides_no_label(
    cloud: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(redactor, "_known_secret_set", set())
    monkeypatch.setattr(redactor, "_known_secrets", ())
    first, second = _contract(cloud), {**_contract(cloud), "id": "garden.paths"}
    first["builds"] = [{"id": "load", "properties": {"password": PASSWORD}}]
    first["labels"]["note"] = PASSWORD
    second["labels"]["note"] = PASSWORD
    second["exposes"][0]["contract"]["schema"][0]["description"] = f"ask {PASSWORD}"
    before = texts.all_label_refusals(second)

    redactor.register_secrets_from_payload(first)
    with pytest.raises(UnsupportedBindingError, match=r"labels\.note holds a credential"):
        _module(cloud, first)

    assert before == texts.all_label_refusals(second) == []
    texts._warn_once.cache_clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="fluid.cli"):
        module = _module(cloud, second)
    assert PASSWORD in module  # the label
    assert "ask ***REDACTED***" in module  # masking too much does no harm
    assert "holds a credential" not in caplog.text
    assert not any("holds a credential" in said for said in validate_governance(second)[1])

    # A host runs it for one of several callers.
    with _isolated_environment():
        assert f"ask {PASSWORD}" in _module(cloud, second)
        assert "ask ***REDACTED***" in _module(
            cloud,
            {
                **second,
                "builds": [{"id": "load", "properties": {"password": PASSWORD}}],
                "labels": {},
            },
        )


@CLOUD
def test_a_password_of_the_environment_is_refused_as_a_label_but_not_for_a_host(
    cloud: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", PASSWORD)
    monkeypatch.setenv("BLANK_TOKEN", " " * 6)
    monkeypatch.setenv("TEAM", PASSWORD)
    contract = _contract(cloud)
    contract["exposes"][0]["labels"]["team"] = "{{ env.TEAM }}"
    contract = resolve_env_templates_in_contract(contract)
    with pytest.raises(UnsupportedBindingError, match=r"labels\.team holds a credential"):
        _module(cloud, contract)
    with _isolated_environment():
        assert texts.all_label_refusals(contract) == []
    assert texts.all_label_refusals(contract) != []


def test_what_a_build_runs_with_is_not_changed() -> None:
    contract = {"id": "p", "builds": [{"properties": {"comment": URL, "x": {"title": URL}}}]}
    assert texts.published_texts(contract) is contract


def test_the_description_of_a_job_is_masked() -> None:
    contract = _contract("aws")
    task = {"taskId": "load", "type": "provider_action", "action": "aws.glue.ensure_job"}
    task["params"] = {
        "name": "load",
        "role": "arn:aws:iam::000000000000:role/garden",
        "script_location": "s3://garden-readings/load.py",
        "description": f"Loads from {URL}",
    }
    contract["orchestration"] = {"engine": "airflow", "tasks": [task]}
    contract = resolve_env_templates_in_contract(contract)
    actions = native_actions(contract, LOG, offline=True, target="aws")
    (job,) = get_iac_plugin("aws").emit(contract, actions)["aws_glue_job"].values()
    assert job["description"] == "Loads from https://ann:***REDACTED***@db.garden.test/raw"


@CLOUD
@pytest.mark.parametrize("key", sorted(texts.TEXT_FIELDS))
def test_a_label_is_refused_whatever_its_key_is(cloud: str, key: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"][key] = URL
    contract = resolve_env_templates_in_contract(contract)
    with pytest.raises(UnsupportedBindingError, match=rf"exposes\[0\]\.labels\.{key} holds"):
        _module(cloud, contract)


def test_a_genie_space_holds_no_credential() -> None:
    contract = _contract("databricks")
    contract["description"] = f"All beds, from {URL}"
    contract["extensions"] = {"databricksGenie": {}}
    contract["exposes"][0]["description"] = f"One bed, from {URL}"
    column = contract["exposes"][0]["contract"]["schema"][0]
    column["businessDefinition"] = f"See {URL}"
    column["validationRules"] = [{"type": "enum", "constraint": f"beds|{URL}"}]
    compiled = databricks._compile(contract, os.environ)
    space = databricks._genie(contract, compiled, os.environ).space
    assert "One bed, from https://ann:***REDACTED***@" in repr(space)
    assert PASSWORD not in repr(space)


@CLOUD
@pytest.mark.parametrize(
    "path", [*LABEL_PATHS, ("exposes", "[]", "binding", "labels", "{}")], ids=".".join
)
@pytest.mark.parametrize(
    "placeholder", ["{{ env.TEAM_KEY }}", "{{env.PG_PASSWORD}}", "{{ secrets.TEAM }}"]
)
def test_a_label_that_would_show_a_placeholder_is_refused(
    cloud: str, path: Any, placeholder: str
) -> None:
    contract = _put(_contract(cloud), path, f"beds {placeholder}")
    with pytest.raises(UnsupportedBindingError) as caught:
        _module(cloud, contract)
    assert caught.value.kind == "credential-variable-in-a-label"
    field = path[-2 if path[-1] in ("[]", "{}") else -1]
    name = placeholder.strip("{} ").split(".")[1]
    assert field in str(caught.value) and name in str(caught.value)
    assert "rename the variable" in " ".join(caught.value.remediation)
    assert [name in found for _where, found in texts.unfilled_labels(contract)] == [True]


@CLOUD
@pytest.mark.parametrize(
    "team,strict,code", [("TEAM_KEY", False, 0), ("TEAM_KEY", True, 1), ("TEAM_NAME", True, 0)]
)
def test_validate_warns_of_a_label_that_apply_refuses(
    cloud: str,
    team: str,
    strict: bool,
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(team, "beds")
    monkeypatch.chdir(tmp_path)
    contract = _contract(cloud)
    contract["exposes"][0]["labels"] = {"team": "{{ env.%s }}" % team}
    del contract["exposes"][0]["semantics"]
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), "utf-8")
    argv = ["validate", "contract.fluid.yaml", "--format", "json"]
    args = build_parser().parse_args(argv + ["--strict"] * strict)

    assert args.func(args, LOG) == code

    report = capsys.readouterr().out
    advice = "Or write the label's value in the contract itself"
    assert (advice in report) == (team == "TEAM_KEY")
    assert ("exposes[0].labels.team needs {{ env.TEAM_KEY }}" in report) == (team == "TEAM_KEY")


@pytest.mark.parametrize(
    "label,kind", [("{{ env.TEAM_KEY }}", texts.UNFILLED_LABEL), (URL, texts.CREDENTIAL_IN_LABEL)]
)
def test_plan_stops_at_a_label_when_another_variable_is_unset_too(
    label: str, kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STAGE", raising=False)
    monkeypatch.chdir(tmp_path)
    contract = _contract("aws")
    contract["exposes"][0]["labels"] = {"team": label}
    contract["description"] = "The beds of {{ env.STAGE }}"
    del contract["exposes"][0]["semantics"]
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), "utf-8")
    args = build_parser().parse_args(["plan", "contract.fluid.yaml", "--out", "plan.json"])

    with pytest.raises(CLIError) as caught:
        args.func(args, LOG)

    assert caught.value.context["kind"] == kind
    assert not Path("plan.json").exists()
    assert PASSWORD not in str(caught.value.context)


@CLOUD
@pytest.mark.parametrize("name", ["TEAM_KEY", "FLUID_ENCRYPTION_KEY", "APP_PWD", "DB_PASSWORD"])
def test_a_set_variable_of_such_a_name_reaches_no_label(
    cloud: str, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, "beds-of-the-north")
    contract = _contract(cloud)
    contract["exposes"][0]["labels"]["team"] = "{{ env.%s }}" % name
    with pytest.raises(UnsupportedBindingError, match=rf"labels\.team needs .*{name}"):
        _module(cloud, resolve_env_templates_in_contract(contract))


@CLOUD
def test_a_label_of_an_ordinary_variable_is_not_refused_before_it_is_filled_in(cloud: str) -> None:
    contract = _contract(cloud)
    contract["labels"].update({"stage": "{{ env.STAGE }}", "column": "{{ env.SORT_KEY }}"})
    contract["packaging"] = {"pool": "{{ env.TEAM_KEY }}"}  # a name: refused where names are
    assert texts.unfilled_labels(contract) == []
    assert texts.all_label_refusals(contract) == []


@CLOUD
@pytest.mark.parametrize(
    "words", ["{{ env.PG_PASSWORD }}", "postgres://ann:{{ env.PG_PASSWORD }}@db.garden.test/raw"]
)
def test_a_placeholder_stays_in_a_description(cloud: str, words: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["contract"]["schema"][0]["description"] = words
    assert texts.published_texts(contract) is contract
    assert words in _module(cloud, contract)


@CLOUD
def test_what_only_belongs_to_a_credential_is_none(cloud: str) -> None:
    contract = _contract(cloud)
    held = {
        "secret_scope": "garden-prod-2",  # pragma: allowlist secret
        "auth_profile": "beds2",
        "token_column": "bed_id2",
    }  # pragma: allowlist secret
    contract["builds"] = [{"id": "load", "properties": held}]
    contract["labels"].update({"project": "garden-prod-2", "team": "beds2", "way": "SASL_SSL"})
    assert texts.published_texts(contract) is contract
    assert texts.label_refusals(contract) == []


@CLOUD
@pytest.mark.parametrize(
    "key",
    ["api_key", "token", "client_secret", "secret", "access_token", "auth_token", "db_password"]
    + ["db_pass", "apiKey"],
)
def test_a_label_called_like_a_credential_is_refused(cloud: str, key: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"][key] = "zx814471secret77lm"  # a form nothing recognises
    with pytest.raises(UnsupportedBindingError, match=rf"labels\.{key} holds") as caught:
        _module(cloud, contract)
    assert "zx814471secret77lm" not in f"{caught.value} {caught.value.remediation}"


@CLOUD
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("authorized_by", "Jane Smith"),
        ("author_team", "Data Platform"),
        ("authorTeam", "Data Platform"),
        ("authored_on", "2026-12-01"),
        ("data_authority", "City Garden 2"),
        ("tokenization", "FPE-AES256"),
        ("secretary", "Anna Berg"),
    ],
)
def test_a_name_that_only_contains_such_a_word_is_a_label(cloud: str, key: str, value: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"][key] = value
    contract["description"] = f"Readings of {value}"
    _module(cloud, contract)
    assert texts.published_texts(contract) is contract


@CLOUD
def test_a_random_value_under_such_a_name_is_refused(cloud: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"]["author"] = "Zq8vN2mK4pL7wR1t"
    with pytest.raises(UnsupportedBindingError, match=r"labels\.author holds"):
        _module(cloud, contract)


@CLOUD
def test_the_value_of_such_a_field_hides_no_word_of_a_description(cloud: str) -> None:
    contract = _contract(cloud)
    contract["description"] = "Garden readings per bed"
    contract["extensions"] = {"catalog": {"author_team": "Garden", "tokenization": "Per bed"}}
    assert texts.published_texts(contract) is contract


@CLOUD
@pytest.mark.parametrize(
    "key",
    [
        "db_author_password",
        "authorized_token",
        "tokenizer_api_key",
        "tokenization_key",
        "author_key",
        "pii_tokenization_key",
        "auth_token",
        "token",
    ],
)
def test_such_a_word_hides_no_credentials_name(cloud: str, key: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"][key] = "zx814471secret77lm"
    with pytest.raises(UnsupportedBindingError, match=rf"labels\.{key} holds") as caught:
        _module(cloud, contract)
    assert "its own name" in str(caught.value)
    assert "another name" in str(caught.value.remediation)


@CLOUD
def test_a_label_refused_for_its_text_is_not_told_to_change_its_name(cloud: str) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"]["note"] = f"password: {PASSWORD}"
    with pytest.raises(UnsupportedBindingError, match=r"labels\.note holds") as caught:
        _module(cloud, contract)
    assert "name" not in str(caught.value).replace("labels.note", "")


@CLOUD
@pytest.mark.parametrize("value", ["sunflower", "ab12", 44718899])
def test_a_label_called_password_is_refused(cloud: str, value: Any) -> None:
    contract = _contract(cloud)
    contract["exposes"][0]["labels"]["password"] = value
    with pytest.raises(UnsupportedBindingError, match=r"labels\.password holds"):
        _module(cloud, contract)


@CLOUD
def test_a_plain_word_the_contract_holds_as_a_password_stays(cloud: str) -> None:
    contract = _contract(cloud)
    held = {"password": "postgres", "routingKey": "garden-beds"}  # pragma: allowlist secret
    contract["builds"] = [{"id": "load", "properties": held}]
    contract["labels"].update({"stage": "postgresql", "team": "garden-beds"})
    assert texts.published_texts(contract) is contract
    assert texts.label_refusals(contract) == []


def test_a_field_that_is_itself_a_credential_is_not_shown() -> None:
    contract = {**_contract("aws"), "extensions": {URL: {"description": URL}}}
    contract["labels"] = {URL: "beds"}
    errors, warnings = validate_governance(contract)
    assert errors and warnings
    assert PASSWORD not in " ".join([*errors, *warnings])


@CLOUD
@pytest.mark.parametrize("odd", [{"a": ["b"]}, ["b"], None, 3, 2.5, True])
def test_a_field_of_another_shape_than_expected_stops_nothing(cloud: str, odd: Any) -> None:
    contract = _contract(cloud)
    entry = {"name": odd, "key": odd, "value": odd, "password": odd, 7: odd}
    contract["builds"] = [{"id": "load", "properties": {"env": [entry], "tokens": entry}}]
    contract["extensions"] = {"beds": {"description": odd, "comment": entry, "labels": odd}}
    texts.published_texts(contract)
    texts.label_refusals(contract)
    _module(cloud, contract)


@CLOUD
def test_an_integer_too_long_to_print_stops_no_check(cloud: str) -> None:
    long = 10**5000
    contract = _contract(cloud)
    contract["description"] = f"password: {PASSWORD}"
    contract["labels"][long] = "daily"
    contract["labels"]["beds"] = {long: long}
    contract["metadata"][long] = {"description": f"password: {PASSWORD}", long: long}
    contract["exposes"][0]["labels"][long] = long

    assert PASSWORD not in texts.published_texts(contract)["description"]
    assert texts.masked_fields(contract) == ["description", "metadata..description"]
    assert texts.label_refusals(contract) == texts.unfilled_labels(contract) == []


def test_a_label_of_a_local_contract_is_not_refused() -> None:
    contract = _put(_contract("aws"), ("labels", "{}"), URL)
    contract["exposes"][0]["binding"] = {"platform": "local", "location": {"path": "out.csv"}}
    assert texts.label_refusals(contract) == []


def _shipped() -> List[Path]:
    found = [
        path
        for folder in ("fluid_build", "examples")
        for path in sorted((ROOT / folder).rglob("*.fluid.yaml"))
    ]
    assert len(found) > 20
    return found


@pytest.mark.parametrize("path", _shipped(), ids=lambda p: str(p.relative_to(ROOT)))
def test_a_shipped_contract_is_published_as_it_is(path: Path) -> None:
    contract = yaml.safe_load(path.read_text("utf-8"))
    assert texts.published_texts(contract) is contract
    assert texts.label_refusals(contract) == []
