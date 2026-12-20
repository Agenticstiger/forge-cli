# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An alert route's ``connection`` is an id, not a connection, and an export keeps it.

The schema says a route carries no secret: ``alerts.routes[].connection`` names the scheduler
connection that holds the address, the URL or the key (``hooks_conn``). The rule that keeps a
connection out of a published document (a build's ``connection`` block holds a host, a user and
password placeholders) dropped that key whatever it held, so a webhook route that went through
ODCS came back without it and no longer validated ("connection is required for a webhook
route"). A plain id under ``alerts.routes[]`` stays; a connection block, a URL, an address or
a key under that key, and a ``connection`` anywhere else, still go.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.alerts import contract_alert_findings
from fluid_build.api.catalog_publication import _published_contract
from fluid_build.providers._export_safety import DROP, strip_internal
from fluid_build.providers.odcs import OdcsProvider
from fluid_build.schema_manager import FluidSchemaManager
from tests._growth_support import assert_linear_growth

pytestmark = pytest.mark.unit


def _contract(route: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gold.library.loans_v1",
        "name": "Library loans",
        "description": "Books out on loan, per branch.",
        "domain": "library",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "circulation", "email": "desk@library.example"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "string", "required": True}]},
            }
        ],
        "alerts": {"routes": [route]},
    }


#: Pieces of random-looking text; the vendor keys below are built from them, so no whole key is
#: written in this file.
_P, _Q, _R = "aB3dE5gH7jK9", "mN2pQ4sT6vX8", "zC1fGhI2jK3l"

_WEBHOOK = {"name": "desk", "kind": "webhook", "connection": "hooks_conn", "events": ["failure"]}


def _schema_errors(document: Dict[str, Any]) -> List[str]:
    import jsonschema

    schema = FluidSchemaManager().get_schema(document["fluidVersion"])
    validator = jsonschema.Draft202012Validator(schema)
    return [e.message for e in validator.iter_errors(document)]


def _stripped(block: Dict[str, Any]) -> Any:
    return strip_internal(copy.deepcopy(block), [0])


def test_the_source_contract_is_valid() -> None:
    contract = _contract(_WEBHOOK)
    assert _schema_errors(contract) == []
    assert contract_alert_findings(contract)[0] == []


def test_a_webhook_route_keeps_its_connection_id_through_odcs() -> None:
    provider = OdcsProvider(version="v3.2.0")
    exported = provider.render(_contract(_WEBHOOK))

    extras = next(
        p["value"] for p in exported["customProperties"] if p.get("property") == "fluidExtras"
    )
    assert extras["root"]["alerts"]["routes"][0]["connection"] == "hooks_conn"

    imported = provider.import_contract(exported)
    assert imported["alerts"]["routes"][0]["connection"] == "hooks_conn"
    assert _schema_errors(imported) == []
    errors, _warnings = contract_alert_findings(imported)
    assert errors == []


def test_the_fluid_spec_a_catalog_holds_keeps_the_connection_id() -> None:
    published = _published_contract(_contract(_WEBHOOK))
    assert published["alerts"]["routes"][0]["connection"] == "hooks_conn"


@pytest.mark.parametrize(
    "connection",
    [
        "hooks_conn",
        "smtp_default",
        "slack_default",
        "pagerduty_events_default",
        "ops-webhook-prod",
        "team42_hook",
        "a.b-c_9",
        "ProductionWebhookConnectionForTheCirculationDesk",
        "_".join(["hooks"] * 41),
        # names in camelCase or PascalCase switch case at every word, and digits end a word
        "msTeamsDataOpsProd",
        "slackOpsTeamEuProd",
        "SmtpEuProdEngQ3",
        "pagerDutyEventsV2Eu",
        "awsS3Eu1Prod",
        "slackAlertsEuWest1Az2Prod",
        "dataOpsTeamPagerDutyEuWest1Prod",
        "circulationDeskSlackProd",
        "SMTPAlertsProd",
        "AWSLambdaOpsProd",
        "libraryLoansWebhook_prod",
        "Library-Loans-Webhook",
        "loansDesk.slackProd",
        # a word that ends in digits, then a separator and a word of its own
        "slackOpsEu1_prod",
        "dataDutyEu1_prod",
        "coreInfraProdEu1_dev",
        "pagerProdEngTeamV2_dev",
        "ingest_A1B2C3_prod",
    ],
)
def test_a_plain_connection_id_stays(connection: str) -> None:
    kept = _stripped(
        {"alerts": {"routes": [{"name": "r", "kind": "webhook", "connection": connection}]}}
    )
    assert kept["alerts"]["routes"][0]["connection"] == connection


@pytest.mark.parametrize(
    "connection",
    [
        "https://user:" + "hunter2@hooks.library.example/x",
        "https://hooks.library.example/services/T0/B0/xyz",
        "hooks.library.example:8080/x",
        "user@hooks.library.example",
        "a b",
        "a/b",
        "{{ env.HOOK }}",
        "",
        "H" * 251,
        "0123456789abcdef" * 2,
        "123e4567-e89b-12d3-a456-426614174000",
        "aB3dE5gH7jK9" + "mN2pQ4sT6vX8zC1f",
        "AKIA" + "IOSFODNN7EXAMPLE",
        # a vendor key that has a prefix and separators: each piece, or the pieces run together,
        # reads as a key
        "SG." + _P + _Q[:10] + "." + _R + _P + _Q + _R[:7],
        "key-" + "0123456789abcdef" * 2,
        "npm_" + _P + _Q + _R,
        _P + _Q + "." + _R[:6] + "." + _P + _Q + _R + _P[:2],
        "aB3-dE5gH7jK9_" + _Q + _R + _P[:7],
        "y_NbAkKc66ry" + "YTWUXYEu",
        "1a2b3c4d" + "5e6f7a8b",
        # random text of one case is never read as words, nor mixed case that is no camelCase
        "k3j9x2m8" + "q7w1e5r6" + "t4y0",
        "K3J9X2M8" + "Q7W1E5R6" + "T4Y0",
        _P,
        _Q,
        _R,
        "xK9PqL2M" + "nR7TvW4Z",
        "xK9PqL2M" + "nR7TvW4ZaB",
        # a key written in groups of letters and digits is cut into pieces that are no names
        "ab12-cd34-ef56-ab12",
        "aB12-cD34-eF56-gH78",
        "k9Fz-3xQa-Lm2P-x8Rt",
        {"host": "hooks.library.example", "user": "svc"},
        ["hooks_conn"],
        42,
        None,
    ],
)
def test_a_connection_that_is_no_plain_id_still_goes(connection: Any) -> None:
    kept = _stripped(
        {"alerts": {"routes": [{"name": "r", "kind": "webhook", "connection": connection}]}}
    )
    route = kept["alerts"]["routes"][0]
    assert "connection" not in route
    assert route["name"] == "r"


@pytest.mark.parametrize(
    "shape",
    [
        lambda n: ("a1" * n)[:n],
        lambda n: "A" * n,
        lambda n: ("aA" * n)[:n],
        lambda n: ("aA1" * n)[:n],
        lambda n: ("Aa" * n)[:n],
        lambda n: ("aB" * n)[: n - 2] + "cD",
        lambda n: "a" * (n - 1) + "B",
    ],
    ids=["a1", "A", "aA", "aA1", "Aa", "aB-then-cD", "a-then-B"],
)
def test_an_id_of_any_shape_is_read_at_once(shape) -> None:
    # An id is at most 250 characters, so the sizes are 30 and 240: the cost may grow with the
    # length of the id, not faster. A ratio, not a time, so a busy machine that slows both runs
    # alike does not fail it.
    assert_linear_growth(
        lambda size: {
            "alerts": {"routes": [{"name": "r", "kind": "webhook", "connection": shape(size)}]}
        },
        _stripped,
        small=30,
        factor=8,
        rounds=5,
    )


@pytest.mark.parametrize(
    "block",
    [
        # a build's source connection is a block, whatever it holds
        {
            "builds": [
                {
                    "id": "b",
                    "properties": {"source": {"connection": {"host": "db.library.example"}}},
                }
            ]
        },
        # a binding's connection, plain or not
        {
            "exposes": [
                {"exposeId": "e", "binding": {"platform": "postgres", "connection": "lib_pg"}}
            ]
        },
        # a ``routes`` list that is not the alert routes
        {"metadata": {"routes": [{"name": "r", "connection": "hooks_conn"}]}},
        {"routes": [{"name": "r", "connection": "hooks_conn"}]},
        # a route's own options
        {
            "alerts": {
                "routes": [
                    {"name": "r", "kind": "webhook", "options": {"connection": "hooks_conn"}}
                ]
            }
        },
        # the id of another block of alerts
        {"alerts": {"defaults": {"connection": "hooks_conn"}}},
        {"alerts": {"connection": "hooks_conn"}},
        # a ``routes`` that is no list of routes
        {"alerts": {"routes": {"connection": "hooks_conn"}}},
        {"alerts": {"routes": [[{"connection": "hooks_conn"}]]}},
        # an ``alerts`` block that is not the contract's own
        {"x": {"alerts": {"routes": [{"name": "r", "connection": "hooks_conn"}]}}},
        {"builds": [{"alerts": {"routes": [{"name": "r", "connection": "hooks_conn"}]}}]},
        {
            "exposes": [
                {"binding": {"alerts": {"routes": [{"name": "r", "connection": "hooks_conn"}]}}}
            ]
        },
        {
            "customFields": {
                "x": {"alerts": {"routes": [{"name": "r", "connection": "hooks_conn"}]}}
            }
        },
    ],
)
def test_a_connection_outside_the_alert_routes_still_goes(block: Dict[str, Any]) -> None:
    kept = _stripped(block)
    assert "hooks_conn" not in repr(kept) and "lib_pg" not in repr(kept)
    assert "db.library.example" not in repr(kept)


@pytest.mark.parametrize(
    "spelling",
    ["Connection", "CONNECTION", "con.nection", "con-nection", "connection ", "connection\n"],
)
def test_only_the_schemas_own_key_is_kept(spelling: str) -> None:
    kept = _stripped({"alerts": {"routes": [{"name": "r", spelling: "hooks_conn"}]}})
    assert "hooks_conn" not in repr(kept)


def test_the_route_of_a_linux_foundation_document_keeps_its_connection_id() -> None:
    """The Linux Foundation ODPS parks the root keys it has no field for under ``customFields``."""
    route = {"name": "r", "kind": "webhook", "connection": "hooks_conn"}
    kept = _stripped({"customFields": {"alerts": {"routes": [route]}}})
    assert kept["customFields"]["alerts"]["routes"][0]["connection"] == "hooks_conn"


def test_the_keys_beside_the_connection_id_are_held_to_the_same_rules() -> None:
    route = {
        "name": "desk",
        "kind": "webhook",
        "connection": "hooks_conn",
        "options": {"api_key": "hunter2", "label": "ops"},  # pragma: allowlist secret
        "to": ["desk@library.example"],
    }
    kept = _stripped({"alerts": {"routes": [route]}})["alerts"]["routes"][0]
    assert kept["connection"] == "hooks_conn"
    assert kept["options"] == {"label": "ops"}
    assert kept["to"] == ["desk@library.example"]


def test_an_alerts_block_of_only_a_dropped_connection_is_no_longer_empty() -> None:
    kept = strip_internal(
        {"alerts": {"routes": [{"name": "r", "kind": "webhook", "connection": "hooks_conn"}]}}, [0]
    )
    assert kept is not DROP


def _route_named(node: Any, name: str) -> Any:
    """The first mapping in ``node`` that is the route called ``name``, found at any depth."""
    if isinstance(node, dict):
        if node.get("name") == name and node.get("kind") == "webhook":
            return node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            found = _route_named(item, name)
            if found is not None:
                return found
    return None


def test_the_other_exports_that_carry_the_alerts_block_keep_the_connection_id() -> None:
    from fluid_build.providers.odps_standard.provider import BitolOdpsProvider
    from fluid_build.providers.opds.opds import OdpsProvider

    contract = _contract(_WEBHOOK)
    linux_foundation = OdpsProvider().render(copy.deepcopy(contract))["artifacts"]
    assert _route_named(linux_foundation, "desk")["connection"] == "hooks_conn"
    bitol = BitolOdpsProvider().render(copy.deepcopy(contract))
    assert _route_named(bitol, "desk")["connection"] == "hooks_conn"


@pytest.mark.parametrize(
    "value",
    [
        "hooks_conn",
        "smtp_default",
        "a",
        "0123456789abcdef" + "0123",
        "0123456789abcdef" + "012",
        "12345" * 5,
        "123e4567-e89b-12d3-" + "a456-426614174000",
        "aB3dE5gH7jK9" + "mN2pQ4sT6vX8zC1f",
        "ProductionWebhookConnectionForTheCirculationDesk",
        "abcdefghijklmnopqrstuvwxyz",
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ0",
        "token-token-token-token-token-token",
    ],
)
def test_the_key_shape_rule_is_the_alert_route_checks(value: str) -> None:
    """What an export reads as a key under ``connection`` is what ``fluid validate`` refuses
    there: the two rules are one."""
    from fluid_build.alerts import routes
    from fluid_build.providers import _export_safety

    assert _export_safety._key_shaped(value) == routes._key_shaped(value)


def test_the_key_shape_rule_agrees_on_random_tokens_and_words() -> None:
    import random

    from fluid_build.alerts import routes
    from fluid_build.providers import _export_safety

    rng = random.Random(1385)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    words = ["hooks", "circulation", "desk", "alerts", "library", "Connection", "Webhook"]
    for _ in range(300):
        token = "".join(rng.choice(alphabet) for _ in range(rng.randint(8, 48)))
        phrase = "".join(rng.choice(words) for _ in range(rng.randint(1, 8)))
        for value in (token, phrase, token.lower(), phrase + "_" + token[:6]):
            assert _export_safety._key_shaped(value) == routes._key_shaped(value), value
