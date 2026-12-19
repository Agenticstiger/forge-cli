# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Linux Foundation ODPS v4.1 export states what the contract states, and no more.

Each test is a claim the export used to make on its own:

* two freshness objectives: ``maxAgeHours`` from a guess at the build's schedule (24 for a
  schedule it did not even read) next to the declared ``freshnessSLO``;
* a ``monthly`` availability window nobody declared;
* a ``productVersion`` cut to its major from the id (``_v1`` gives ``1``), or ``1.0.0``
  when nothing names one;
* a ``_legacy`` block repeating ``details``;
* a schema URL that is a web page on a moving branch;
* no ``categories`` although the contract names its domain;
* the owner team published as the legal entity that holds the data;
* every build carried whole in ``x-fluid``, its source connection included.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict

import pytest

from fluid_build.providers._export_safety import carried_builds
from fluid_build.providers.opds.opds import OdpsProvider
from fluid_build.providers.opds.validator import validate_against_opds_schema

pytestmark = pytest.mark.unit

CANONICAL_SCHEMA_URL = "https://opendataproducts.org/v4.1/schema/odps.json"

CONTRACT: Dict[str, Any] = {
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
            },
            "contract": {"schema": [{"name": "loan_id", "type": "STRING", "required": True}]},
            "qos": {"availability": "99.5%", "freshnessSLO": "PT26H"},
        }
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
                        "host": "{{ env.PGHOST }}",
                        "user": "{{ env.PGUSER }}",
                        "password": "{{ env.SOURCE_PASSWORD }}",
                    },
                    "streams": ["public.loans"],
                }
            },
            "execution": {"trigger": {"type": "schedule", "schedule": "0 4 * * *"}},
            "outputs": ["loans"],
        }
    ],
}


def _product(contract: Dict[str, Any] = CONTRACT) -> Dict[str, Any]:
    return _document(contract)["product"]


def _document(contract: Dict[str, Any] = CONTRACT) -> Dict[str, Any]:
    rendered = OdpsProvider().render(copy.deepcopy(contract))
    return rendered["artifacts"]


def _changed(**changes: Any) -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    for path, value in changes.items():
        node = contract
        *parents, last = path.split("__")
        for part in parents:
            node = node[int(part)] if part.isdigit() else node[part]
        if value is None:
            node.pop(last, None)
        else:
            node[last] = value
    return contract


# ── #1382: one freshness objective, the declared one ──────────────────────


def test_the_declared_freshness_objective_is_the_max_age() -> None:
    sla = _product()["SLA"]
    assert sla["freshness"] == {
        "slo": "PT26H",
        "format": "ISO8601",
        "schedule": "0 4 * * *",
        "maxAgeHours": 26,
    }
    assert {"dimension": "updateFrequency", "objective": 26, "unit": "hours"} in sla["declarative"][
        "default"
    ]["dimensions"]


def test_no_availability_window_is_claimed() -> None:
    assert _product()["SLA"]["availability"] == {"target": "99.5%"}


def test_without_an_objective_the_schedule_gives_the_max_age() -> None:
    sla = _product(_changed(exposes__0__qos={"availability": "99.5%"}))["SLA"]
    assert sla["freshness"] == {"schedule": "0 4 * * *", "maxAgeHours": 24}


@pytest.mark.parametrize(
    ("schedule", "hours"),
    [
        ("0 * * * *", 1),
        ("0 4 * * *", 24),
        ("0 6,18 * * *", 12),
        ("0 0 * * 0", 168),
        ("0 0 * * 1-5", 72),
        ("@daily", 24),
    ],
)
def test_the_schedule_is_read_for_the_longest_wait_between_runs(schedule: str, hours: int) -> None:
    contract = _changed(exposes__0__qos=None)
    contract["builds"][0]["execution"]["trigger"]["schedule"] = schedule
    assert _product(contract)["SLA"]["freshness"]["maxAgeHours"] == hours


def test_a_schedule_whose_longest_wait_depends_on_the_calendar_states_none() -> None:
    """The first of each month is 28 to 31 days apart: no single objective."""
    contract = _changed(exposes__0__qos=None)
    contract["builds"][0]["execution"]["trigger"]["schedule"] = "0 0 1 * *"
    sla = _product(contract)["SLA"]
    assert sla["freshness"] == {"schedule": "0 0 1 * *"}
    assert "declarative" not in sla


def test_the_legacy_cron_key_is_read_as_well() -> None:
    contract = _changed(exposes__0__qos=None)
    contract["builds"][0]["execution"]["trigger"] = {"type": "schedule", "cron": "0 * * * *"}
    assert _product(contract)["SLA"]["freshness"]["maxAgeHours"] == 1


def test_an_objective_that_does_not_parse_is_kept_and_not_replaced_by_a_guess() -> None:
    sla = _product(_changed(exposes__0__qos={"freshnessSLO": "26 hours"}))["SLA"]
    assert sla["freshness"] == {"slo": "26 hours", "schedule": "0 4 * * *"}
    assert "declarative" not in sla


def test_an_objective_in_minutes_is_stated_in_minutes() -> None:
    sla = _product(_changed(exposes__0__qos={"freshnessSLO": "PT90M"}))["SLA"]
    assert "maxAgeHours" not in sla["freshness"]
    assert sla["declarative"]["default"]["dimensions"] == [
        {"dimension": "updateFrequency", "objective": 90, "unit": "minutes"}
    ]


def test_no_build_and_no_qos_state_no_sla() -> None:
    contract = _changed(exposes__0__qos=None, builds=None)
    assert "SLA" not in _product(contract)


def test_a_declared_metadata_sla_is_the_freshness_objective_the_dimension_states() -> None:
    contract = _changed(exposes__0__qos=None)
    contract["metadata"]["sla"] = {"freshness": {"maxAgeHours": 6}}
    sla = _product(contract)["SLA"]
    assert sla["freshness"] == {"maxAgeHours": 6}
    assert sla["declarative"]["default"]["dimensions"] == [
        {"dimension": "updateFrequency", "objective": 6, "unit": "hours"}
    ]


def test_the_schedule_of_another_ports_build_is_not_this_ports() -> None:
    """``loans`` is written by no build: the build of ``renewals`` says nothing about it."""
    contract = copy.deepcopy(CONTRACT)
    renewals = copy.deepcopy(contract["exposes"][0])
    renewals["exposeId"] = "renewals"
    contract["exposes"].append(renewals)
    contract["exposes"][0]["qos"] = {"availability": "99.5%"}
    contract["builds"][0]["outputs"] = ["renewals"]
    assert "freshness" not in _product(contract)["SLA"]


def test_the_only_build_without_outputs_is_the_ones_that_writes_the_port() -> None:
    contract = _changed(exposes__0__qos=None)
    del contract["builds"][0]["outputs"]
    assert _product(contract)["SLA"]["freshness"]["maxAgeHours"] == 24


def test_a_schedule_with_a_wait_of_minutes_states_it_in_minutes() -> None:
    """``0,30 3 * * *`` waits 23 h 30 min between runs: no whole hours, so no ``maxAgeHours``,
    and the dimension takes the largest unit that states it exactly."""
    contract = _changed(exposes__0__qos=None)
    contract["builds"][0]["execution"]["trigger"]["schedule"] = "0,30 3 * * *"
    sla = _product(contract)["SLA"]
    assert "maxAgeHours" not in sla["freshness"]
    assert sla["declarative"]["default"]["dimensions"] == [
        {"dimension": "updateFrequency", "objective": 1410, "unit": "minutes"}
    ]


def test_a_legacy_build_that_writes_the_port_is_its_build() -> None:
    contract = _changed(exposes__0__qos=None, builds=None)
    contract["build"] = {
        "outputs": ["loans"],
        "execution": {"trigger": {"type": "schedule", "cron": "0 3 * * *"}},
    }
    assert _product(contract)["SLA"]["freshness"]["maxAgeHours"] == 24


@pytest.mark.parametrize(
    ("slo", "labelled"),
    [("PT26H", True), ("P1W", True), ("daily", False), (24, False), ("Pending", False)],
)
def test_only_an_iso_duration_is_labelled_iso_8601(slo: Any, labelled: bool) -> None:
    freshness = _product(_changed(exposes__0__qos={"freshnessSLO": slo}))["SLA"]["freshness"]
    assert freshness["slo"] == slo
    assert ("format" in freshness) is labelled


# ── #1383: the header states the contract's own values ───────────────────


def test_the_product_version_is_the_full_version() -> None:
    assert _product()["details"]["en"]["productVersion"] == "1.0.0"


def test_the_contract_version_wins_over_the_exposes() -> None:
    assert _product(_changed(version="2.3.1"))["details"]["en"]["productVersion"] == "2.3.1"


def test_no_version_named_anywhere_states_none() -> None:
    """Not ``1.0.0``, and not the ``1`` the id's ``_v1`` suffix gives."""
    contract = _changed(exposes__0__version=None)
    assert "productVersion" not in _product(contract)["details"]["en"]


def test_exposes_with_different_versions_state_no_product_version() -> None:
    contract = copy.deepcopy(CONTRACT)
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"], second["version"] = "renewals", "2.0.0"
    contract["exposes"].append(second)
    assert "productVersion" not in _product(contract)["details"]["en"]


def test_there_is_no_legacy_block() -> None:
    assert "_legacy" not in _product()


def test_the_schema_is_the_canonical_url() -> None:
    assert _document()["schema"] == CANONICAL_SCHEMA_URL


def test_the_cli_names_the_same_schema_url() -> None:
    from fluid_build.cli import odps

    assert odps.ODPS_4_1_SCHEMA_URL == CANONICAL_SCHEMA_URL


def test_the_domain_is_the_category() -> None:
    assert _product()["details"]["en"]["categories"] == ["Lending"]


def test_a_contract_without_a_domain_states_no_category() -> None:
    assert "categories" not in _product(_changed(domain=None))["details"]["en"]


def test_the_owner_team_is_not_the_legal_entity() -> None:
    """FLUID names no organisation: no ``dataHolder``, and the owner stays FLUID's own."""
    product = _product()
    assert "dataHolder" not in product
    assert product["x-fluid"]["owner"] == {"team": "library-team", "slack": "#library-team"}


# ── #1386: x-fluid carries each build by allow-list ───────────────────────


def test_x_fluid_carries_each_build_in_its_published_form() -> None:
    builds = _product()["x-fluid"]["builds"]
    assert builds == carried_builds(CONTRACT["builds"])
    text = json.dumps(_document())
    for leaked in ("PGHOST", "PGUSER", "SOURCE_PASSWORD", "connection"):
        assert leaked not in text


# ── the whole document ───────────────────────────────────────────────────


def test_the_document_validates_against_the_vendored_schema() -> None:
    valid, errors, _ = validate_against_opds_schema(_document())
    assert valid, errors


# ── a binding's values reach the document as a URL without credentials, or not at all ──


def _binding_changed(location: dict) -> dict:
    contract = copy.deepcopy(CONTRACT)
    contract["exposes"][0]["binding"] = {"platform": "aws", "format": "csv", "location": location}
    return contract


def test_a_url_of_the_binding_loses_its_user_and_password() -> None:
    contract = _binding_changed({"url": "https://minio:lib-pw-0004@minio.example:9000/lib"})
    document = _document(contract)
    assert document["product"]["dataAccess"]["default"]["accessURL"] == (
        "https://minio.example:9000/lib"
    )
    assert "lib-pw-0004" not in json.dumps(document)


def test_a_credential_named_placeholder_of_the_binding_is_not_written() -> None:
    document = _document(_binding_changed({"bucket": "lib-archive", "path": "{{ env.API_TOKEN }}"}))
    assert "API_TOKEN" not in json.dumps(document)


@pytest.mark.parametrize("outputs", [5, True, "loans", {"loans": 1}])
def test_outputs_that_are_not_a_list_name_no_build(outputs: Any) -> None:
    """A string ``outputs`` is not a list of ids, and ``"loans_v2"`` is not ``"loans"``."""
    contract = _changed(exposes__0__qos=None)
    contract["builds"][0]["outputs"] = outputs
    assert "SLA" not in _product(contract) or "freshness" not in _product(contract)["SLA"]


@pytest.mark.parametrize("hours", [10**11, 10**30])
def test_a_max_age_no_timedelta_holds_states_no_dimension(hours: int) -> None:
    contract = _changed(exposes__0__qos=None)
    contract["metadata"]["sla"] = {"freshness": {"maxAgeHours": hours}}
    sla = _product(contract)["SLA"]
    assert sla["freshness"] == {"maxAgeHours": hours}
    assert "declarative" not in sla


def test_the_location_of_a_legacy_expect_is_held_to_the_rule_of_a_binding_location() -> None:
    """``expects`` rides in ``x-fluid``; a credential in front of a host in its location, whatever
    characters the password holds, is left out as it is from a binding's location."""
    password = "hunter2"  # pragma: allowlist secret
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "sample.loans_v1",
        "name": "Sample Loans",
        "metadata": {"owner": {"team": "library-team"}},
        "exposes": [],
        "expects": [
            {
                "id": "src",
                "provider": "postgres",
                "location": {"database": f"libuser:Zq9/{password}@db.library.example"},
            }
        ],
    }
    rendered = OdpsProvider().render(contract)
    assert password not in json.dumps(rendered)
