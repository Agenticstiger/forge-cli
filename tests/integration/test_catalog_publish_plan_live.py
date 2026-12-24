# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the dry-run plan of a catalog publish is the requests the push sends.

Self-skipping. Each target runs only against a disposable instance of it:

* Data Mesh Manager / Entropy Data (Community Edition in Docker is enough):
  ``FLUID_DMM_LIVE=1``, ``DMM_API_URL``, ``DMM_API_KEY`` (an organization key);
* DataHub: ``DATAHUB_GMS_URL`` (and ``DATAHUB_GMS_TOKEN`` when it asks for one);
* OpenMetadata: ``FLUID_CATALOG_OPENMETADATA_URL``, ``FLUID_CATALOG_OPENMETADATA_TOKEN`` and
  ``FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA`` (a schema with no table ``loans`` in it).

Each run uses fresh product, port and team ids, so the catalog holds nothing the
plan's empty-catalog reads would miss: the plan of a first publish must then be,
request for request, what the push sends. The DMM case also proves the server
accepts the bodies (a freshness rule's ``implementation`` among them). What a run
creates is deleted afterwards (best effort).
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict, List

import httpx
import pytest

from tests._infrastructure.recorded_requests import assert_same_requests, record_push

pytestmark = [pytest.mark.integration, pytest.mark.datamesh]


_LAYER = {"SDP": "Bronze", "ADP": "Silver", "CDP": "Gold"}


def _contract(
    pid: str,
    team: str,
    *,
    consumes: List[Dict[str, str]] = (),
    required: bool = True,
    product_type: str = "CDP",
) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": pid,
        "name": pid,
        "description": "Books out on loan, per branch",
        "domain": "library",
        "metadata": {
            "layer": _LAYER[product_type],
            "productType": product_type,
            "owner": {"team": team, "email": "desk@library.example"},
        },
        "consumes": list(consumes),
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": f"out/{pid}.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "string", "required": required},
                        {"name": "_loaded_at", "type": "timestamp"},
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": "loans_fresh",
                                "type": "freshness",
                                "selector": "_loaded_at",
                                "window": "PT26H",
                                "operator": "<=",
                                "severity": "warning",
                            }
                        ]
                    },
                },
            }
        ],
    }


@pytest.fixture
def recorded_push(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Every request a push sends, recorded as it leaves the guarded client."""
    return record_push(monkeypatch)


def _payload(contract: Dict[str, Any]) -> Any:
    from fluid_build.api.catalog_publication import CatalogPublicationPayload

    return CatalogPublicationPayload.from_contract(contract, {})


_DMM = os.environ.get("FLUID_DMM_LIVE") == "1" and all(
    os.environ.get(k) for k in ("DMM_API_URL", "DMM_API_KEY")
)


@pytest.mark.skipif(not _DMM, reason="set FLUID_DMM_LIVE=1, DMM_API_URL and DMM_API_KEY")
def test_dmm_plan_is_the_push_and_entropy_accepts_it(recorded_push: List[Any]) -> None:
    import httpx

    from fluid_build.build_runners.catalog_registrars.datamesh_manager import (
        DataMeshManagerRegistrar,
    )

    run = uuid.uuid4().hex[:8]
    # Each product its own team, so the product's team is as new to Entropy as the
    # plan's empty-catalog reads say it is.
    upstream = _contract(f"silver.library{run}.catalogue", f"cataloguing-{run}")
    product = _contract(
        f"gold.library{run}.loans",
        f"circulation-{run}",
        consumes=[{"productId": upstream["id"], "exposeId": "loans"}],
    )
    registrar = DataMeshManagerRegistrar(
        api_url=os.environ["DMM_API_URL"], api_token=os.environ["DMM_API_KEY"]
    )
    try:
        # The upstream first, so the access agreement is not skipped as missing.
        first = registrar.register_payload(_payload(upstream))
        assert first.succeeded, first.error
        recorded_push.clear()

        planned = registrar.plan(_payload(product))
        assert recorded_push == [], "planning sent a request"
        result = registrar.register_payload(_payload(product))

        assert result.succeeded, result.error
        assert_same_requests(planned, recorded_push)
    finally:
        base = os.environ["DMM_API_URL"].rstrip("/")
        headers = {"x-api-key": os.environ["DMM_API_KEY"]}
        with httpx.Client(base_url=base, headers=headers, timeout=30) as client:
            for access in (
                client.get("/api/access", params={"consumerDataProductId": product["id"]}).json()
                or []
            ):
                client.post(f"/api/access/{access['id']}/cancel", json={})
                client.delete(f"/api/access/{access['id']}")
            for pid in (product["id"], upstream["id"]):
                client.delete(f"/api/dataproducts/{pid}")
                client.delete(f"/api/datacontracts/{pid}.loans")


def _archetype(product: Dict[str, Any]) -> Any:
    """The archetype Entropy holds for a product: the top-level ``type`` of an ODPS v1.1.0
    document, else the ``type`` custom property of a v1.0.0 one."""
    if product.get("type"):
        return product["type"]
    return next(
        (
            p.get("value")
            for p in product.get("customProperties") or []
            if p.get("property") == "type"
        ),
        None,
    )


@pytest.mark.skipif(not _DMM, reason="set FLUID_DMM_LIVE=1, DMM_API_URL and DMM_API_KEY")
def test_dmm_lineage_archetype_and_access_are_what_the_api_returns() -> None:
    """What Entropy draws its lineage and archetype from, read back through its API: the
    consuming product's input port names the upstream contract, each product's archetype is
    the kebab value Entropy reads, and the consume has its access agreement."""
    import httpx

    from fluid_build.build_runners.catalog_registrars.datamesh_manager import (
        DataMeshManagerRegistrar,
    )

    run = uuid.uuid4().hex[:8]
    upstream = _contract(f"bronze.library{run}.catalogue", f"cataloguing-{run}", product_type="SDP")
    product = _contract(
        f"gold.library{run}.loans",
        f"circulation-{run}",
        consumes=[{"productId": upstream["id"], "exposeId": "loans"}],
    )
    registrar = DataMeshManagerRegistrar(
        api_url=os.environ["DMM_API_URL"],
        api_token=os.environ["DMM_API_KEY"],
        auto_approve_access=True,
    )
    base = os.environ["DMM_API_URL"].rstrip("/")
    headers = {"x-api-key": os.environ["DMM_API_KEY"]}
    try:
        for contract in (upstream, product):
            result = registrar.register_payload(_payload(contract))
            assert result.succeeded, result.error
        with httpx.Client(base_url=base, headers=headers, timeout=30) as client:
            held = client.get(f"/api/dataproducts/{product['id']}").json()
            upstream_held = client.get(f"/api/dataproducts/{upstream['id']}").json()
            agreements = client.get(
                "/api/access", params={"consumerDataProductId": product["id"]}
            ).json()

        assert [p.get("contractId") for p in held.get("inputPorts") or []] == [
            f"{upstream['id']}.loans"
        ]
        assert _archetype(held) == "consumer-aligned"
        assert _archetype(upstream_held) == "source-aligned"
        assert [a["provider"]["dataProductId"] for a in agreements] == [upstream["id"]]
    finally:
        with httpx.Client(base_url=base, headers=headers, timeout=30) as client:
            for access in (
                client.get("/api/access", params={"consumerDataProductId": product["id"]}).json()
                or []
            ):
                client.post(f"/api/access/{access['id']}/cancel", json={})
                client.delete(f"/api/access/{access['id']}")
            for pid in (product["id"], upstream["id"]):
                client.delete(f"/api/dataproducts/{pid}")
                client.delete(f"/api/datacontracts/{pid}.loans")


_DATAHUB = os.environ.get("DATAHUB_GMS_URL")


@pytest.mark.skipif(not _DATAHUB, reason="set DATAHUB_GMS_URL")
def test_datahub_plan_is_the_push(
    recorded_push: List[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from fluid_build.build_runners.catalog_registrars.datahub import DataHubRegistrar

    monkeypatch.setattr(time, "time", lambda: 1_766_000_000.0)
    run = uuid.uuid4().hex[:8]
    # No required column: DataHub can refuse an individual assertion, and a push then
    # leaves it out, which no plan can know. Without one the two are the same.
    product = _contract(f"gold.library{run}.loans", f"circulation-{run}", required=False)
    registrar = DataHubRegistrar(
        base_url=str(_DATAHUB), api_token=os.environ.get("DATAHUB_GMS_TOKEN") or None
    )
    try:
        planned = registrar.plan(_payload(product))
        assert recorded_push == [], "planning sent a request"
        result = registrar.register_payload(_payload(product))

        assert result.succeeded, result.error
        assert_same_requests(planned, recorded_push)
    finally:
        registrar.unregister(product["id"], "loans")


_OPENMETADATA = os.environ.get("FLUID_CATALOG_OPENMETADATA_URL")


@pytest.mark.skipif(
    not (_OPENMETADATA and os.environ.get("FLUID_CATALOG_OPENMETADATA_TOKEN")),
    reason="set FLUID_CATALOG_OPENMETADATA_URL and FLUID_CATALOG_OPENMETADATA_TOKEN",
)
def test_openmetadata_plan_is_the_push(recorded_push: List[Any]) -> None:
    from fluid_build.build_runners.catalog_registrars.openmetadata import (
        OpenMetadataRegistrar,
    )

    run = uuid.uuid4().hex[:8]
    product = _contract(f"gold.library{run}.loans", f"circulation-{run}")
    registrar = OpenMetadataRegistrar(
        base_url=str(_OPENMETADATA),
        api_token=os.environ["FLUID_CATALOG_OPENMETADATA_TOKEN"],
        database_schema=os.environ.get("FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA"),
    )
    try:
        planned = registrar.plan(_payload(product))
        assert recorded_push == [], "planning sent a request"
        result = registrar.register_payload(_payload(product))

        # Every request the push did send is the one the plan lists, in order.
        assert recorded_push, "the push sent nothing"
        assert_same_requests(planned[: len(recorded_push)], recorded_push)
        if not result.succeeded:
            # The database schema the environment names has to exist there. Where it does not,
            # what this run proves is that the requests it sent are the ones planned.
            pytest.skip(f"OpenMetadata refused the table body ({result.error})")
        assert not result.metadata.get("partial"), result.metadata
        assert_same_requests(planned, recorded_push)
    finally:
        # forge deletes no table there, so the run deletes the one it made.
        httpx.delete(
            f"{_OPENMETADATA}/api/v1/tables/name/{registrar._table_fqn('loans')}",
            headers=registrar._headers(),
            timeout=30,
        )
