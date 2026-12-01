# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every billable GCP resource forge emits carries the cost-attribution key set.

Both engine paths are covered: the OpenTofu emitter (``get_iac_plugin("gcp").emit``) and the
native planner and schedule actions. A resource type that is neither a carrier nor listed as
unable to carry the keys fails the test, so a new emitter has to decide.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterator, List, Mapping, Tuple

import pytest

from fluid_build.attribution import keys
from fluid_build.attribution.carriers import CANNOT_CARRY, CARRIERS, FIELD_LABELS
from fluid_build.attribution.keys import (
    KEY_DOMAIN,
    KEY_ENV,
    attribution_values,
    key_set,
    missing_keys,
    tags_for,
    use_environment,
)
from fluid_build.iac import get_iac_plugin
from fluid_build.providers.gcp.plan.planner import plan_actions
from fluid_build.providers.gcp.plan.schedule import plan_schedule_actions

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_PRODUCT = "Gold.Garden_Plots"


@pytest.fixture(autouse=True)
def _prod_scope():
    """Every test runs as a command given ``--env prod``, unless it opens its own scope."""
    with use_environment("prod"):
        yield


def _exposes() -> List[Dict[str, Any]]:
    schema = [{"name": "id", "type": "integer", "required": True}]
    return [
        {
            "exposeId": "plots",
            "binding": {
                "platform": "gcp",
                "format": "bigquery_table",
                "location": {"project": "garden-prj", "dataset": "plots", "table": "plots"},
            },
            "contract": {"schema": schema},
        },
        {
            "exposeId": "seeds",
            "binding": {
                "platform": "gcp",
                "format": "gcs_bucket",
                "location": {"project": "garden-prj", "bucket": "garden-seeds"},
            },
        },
        {
            "exposeId": "events",
            "binding": {
                "platform": "gcp",
                "format": "pubsub_topic",
                "location": {"project": "garden-prj", "topic": "garden-events"},
            },
        },
    ]


def _contract(*, domain: bool = True, trigger: Mapping[str, Any] = None) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "id": _PRODUCT,
        "name": "Garden plots",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "exposes": _exposes(),
    }
    if domain:
        contract["metadata"]["domain"] = "Garden"
    if trigger:
        contract["execution"] = {"trigger": dict(trigger)}
    return contract


_TRIGGERS = (
    {"type": "schedule", "cron": "0 6 * * *", "properties": {"image": "img"}},
    {"type": "event", "properties": {"image": "img"}},
    {"type": "manual", "properties": {"image": "img"}},
)


def _schedule_actions(contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
    trigger = contract["execution"]["trigger"]
    return plan_schedule_actions(
        trigger, contract, "garden-prj", "europe-west1", logging.getLogger("test")
    )


def _resources(emitted: Mapping[str, Any]) -> Iterator[Tuple[str, str, Mapping[str, Any]]]:
    for rtype, bodies in emitted.items():
        if not rtype.startswith("google_"):
            continue
        for name, body in bodies.items():
            yield rtype, name, body


def _assert_attributed(contract: Mapping[str, Any], emitted: Mapping[str, Any]) -> None:
    expected = tags_for("gcp", contract)
    values = attribution_values(contract)
    seen = set()
    for rtype, name, body in _resources(emitted):
        seen.add(rtype)
        if rtype in CARRIERS["gcp"]:
            assert CARRIERS["gcp"][rtype] == FIELD_LABELS
            labels = body.get("labels") or {}
            for key in key_set("gcp", values):
                assert key in labels, f"{rtype}.{name} lacks {key}"
            for key, value in expected.items():
                assert labels[key] == value, f"{rtype}.{name} {key}"
        else:
            assert rtype in CANNOT_CARRY["gcp"], f"{rtype} is not classified"
    assert seen


@pytest.mark.parametrize("trigger", _TRIGGERS, ids=lambda t: t["type"])
@pytest.mark.parametrize("domain", [True, False], ids=["domain", "no_domain"])
def test_opentofu_emitter_carries_the_key_set(trigger, domain):
    contract = _contract(domain=domain, trigger=trigger)
    emitted = get_iac_plugin("gcp").emit(contract, _schedule_actions(contract))
    _assert_attributed(contract, emitted)


def test_opentofu_emitter_covers_the_carrier_types_it_emits():
    contract = _contract(trigger=_TRIGGERS[1])
    emitted = get_iac_plugin("gcp").emit(contract, _schedule_actions(contract))
    types = {t for t, _, _ in _resources(emitted)}
    assert {
        "google_bigquery_dataset",
        "google_bigquery_table",
        "google_storage_bucket",
        "google_pubsub_topic",
        "google_pubsub_subscription",
        "google_cloud_run_v2_service",
    } <= types


def test_label_rules_apply_to_an_id_with_uppercase_and_dots():
    labels = tags_for("gcp", _contract())
    assert labels["fluid_product_id"] == "gold_garden_plots"
    assert labels[KEY_DOMAIN] == "garden"
    assert all(v == v.lower() and "." not in v for v in labels.values())


def test_a_contract_without_a_domain_has_no_domain_label_anywhere():
    contract = _contract(domain=False, trigger=_TRIGGERS[1])
    emitted = get_iac_plugin("gcp").emit(contract, _schedule_actions(contract))
    for rtype, name, body in _resources(emitted):
        if rtype in CARRIERS["gcp"]:
            assert KEY_DOMAIN not in body["labels"], f"{rtype}.{name}"
    for action in plan_actions(contract, "garden-prj", "europe-west1"):
        assert KEY_DOMAIN not in (action.get("labels") or {})


@pytest.mark.parametrize("trigger", _TRIGGERS, ids=lambda t: t["type"])
def test_native_schedule_actions_carry_the_key_set(trigger):
    contract = _contract(trigger=trigger)
    expected = tags_for("gcp", contract)
    labelled = [a for a in _schedule_actions(contract) if a.get("labels")]
    assert labelled
    for action in labelled:
        for key in key_set("gcp", attribution_values(contract)):
            assert action["labels"][key] == expected[key], action["op"]


def test_native_planner_actions_carry_the_key_set():
    contract = _contract()
    expected = tags_for("gcp", contract)
    labelled = [a for a in plan_actions(contract, "garden-prj", "europe-west1") if a.get("labels")]
    assert labelled
    for action in labelled:
        for key, value in expected.items():
            assert action["labels"][key] == value, action["op"]


def test_without_an_environment_scope_fluid_env_is_absent_and_nothing_else_is_missing():
    with use_environment(None):
        contract = _contract(trigger=_TRIGGERS[1])
        values = attribution_values(contract)
        emitted = get_iac_plugin("gcp").emit(contract, _schedule_actions(contract))
        for rtype, name, body in _resources(emitted):
            if rtype in CARRIERS["gcp"]:
                assert KEY_ENV not in body["labels"], f"{rtype}.{name}"
                assert missing_keys("gcp", body["labels"], values) == ()


def test_a_scheduled_service_keeps_its_hyphenated_domain_label():
    """The label a bill join may already use stays beside the registry keys."""
    contract = _contract(
        trigger={"type": "schedule", "cron": "0 6 * * *", "properties": {"image": "i"}}
    )
    services = [a for a in _schedule_actions(contract) if a.get("op") == "run.ensure_service"]
    assert services
    for action in services:
        assert action["labels"]["fluid-domain"] == keys.gcp_value(contract["metadata"]["domain"])
        assert action["labels"]["managed-by"] == "fluid-forge"
    bare = {k: v for k, v in contract.items() if k != "metadata"}
    bare_services = [a for a in _schedule_actions(bare) if a.get("op") == "run.ensure_service"]
    assert all(a["labels"]["fluid-domain"] == "unknown" for a in bare_services)


def test_the_hyphenated_domain_label_follows_gcps_rule_and_the_registrys_domain():
    """Not raw: it is lower-cased and sanitised, and a top-level ``domain`` counts."""
    top_level = {"id": "gold.parks", "domain": "Parks & Gardens", "metadata": {}}
    assert keys.gcp_service_domain_label(top_level) == {"fluid-domain": "parks___gardens"}
    nested = {"id": "gold.parks", "metadata": {"domain": "Parks Dept"}}
    assert keys.gcp_service_domain_label(nested) == {"fluid-domain": "parks_dept"}
    assert keys.gcp_service_domain_label({"id": "gold.parks"}) == {"fluid-domain": "unknown"}
