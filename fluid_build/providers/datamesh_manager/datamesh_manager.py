# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Data Mesh Manager (Entropy Data) Provider — Production Implementation.

Publishes FLUID contracts as data products **and** data contracts to the
Entropy Data / Data Mesh Manager REST API.

API reference : https://api.entropy-data.com/swagger/index.html
Docs          : https://docs.datamesh-manager.com/dataproducts

Authentication
--------------
All calls require the ``x-api-key`` header.
Generate one at: Profile → Organization → Settings → API Keys.

Environment Variables
---------------------
DMM_API_KEY   (required)  API key for Entropy Data.
DMM_API_URL   (optional)  Base URL, default ``https://api.entropy-data.com``.
"""

from __future__ import annotations

import copy
import logging
import os
import re
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from urllib.parse import quote, unquote, urlparse

from fluid_build.providers.base import BaseProvider, ProviderError
from fluid_build.util.contract import (
    builds_to_canonical_input_ports,
    consumes_to_canonical_ports,
    contract_id_collision,
    description_text,
    expose_contract_id,
    expose_contract_id_for_ref,
    kind_to_dmm_type,
)

if TYPE_CHECKING:
    import httpx as httpx_typing

    HttpClient = httpx_typing.Client
    HttpResponse = httpx_typing.Response
else:
    HttpClient = Any
    HttpResponse = Any

LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_API_URL = "https://api.entropy-data.com"
_TIMEOUT = 30  # seconds
_DEFAULT_DPS_SPECIFICATION = "0.0.1"
_DEFAULT_ODPS_SPECIFICATION = "odps"
_DEFAULT_ODPS_LINEAGE_MODE = "contract"
_ACCESS_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._~-]+")
# ``GET /api/dataproducts`` returns at most this many per page (``p`` from 0).
_PRODUCT_PAGE_SIZE = 1000
_MAX_PRODUCT_PAGES = 1000
_LOCAL_HTTP_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
_SECRET_ERROR_PATTERNS = (
    re.compile(r"(?i)(x-api-key|api[_-]?key|password|token|secret)([\"'\s:=]+)([^\"'\s,;}]+)"),
    re.compile(r"ed_live_[A-Za-z0-9_]+"),
)


def _refuse_dot_segments(path: str) -> None:
    """Refuse a request path with a ``.`` or ``..`` segment, spelled plainly or percent-encoded.
    ``quote`` keeps dots and the HTTP client resolves them, so ``DELETE /api/dataproducts/..``
    would reach the collection above the product."""
    segments = unquote(path.split("?", 1)[0].split("#", 1)[0]).split("/")
    if any(segment in (".", "..") for segment in segments):
        raise ProviderError(
            "Refusing a request path with a '.' or '..' segment: an id that is a dot segment "
            "would reach a different resource than the one it names."
        )


_ODPS_LINEAGE_MODE_ALIASES: Dict[str, str] = {
    "contract": "contract",
    "contract-id": "contract",
    "contract_id": "contract",
    "contractid": "contract",
    "product": "contract",
    "product-lineage": "contract",
    "source-system": "source-system",
    "source_system": "source-system",
    "sourcesystem": "source-system",
    "legacy": "source-system",
    "compat": "source-system",
    "compatibility": "source-system",
}

_STATUS_MAP: Dict[str, str] = {
    "draft": "draft",
    "development": "draft",
    "active": "active",
    "production": "active",
    "deprecated": "deprecated",
    "retired": "retired",
}

_PROVIDER_TYPE_MAP: Dict[str, str] = {
    "gcp": "BigQuery",
    "bigquery": "BigQuery",
    "snowflake": "Snowflake",
    "databricks": "Databricks",
    "aws": "S3",
    "redshift": "Redshift",
    "kafka": "Kafka",
    "s3": "S3",
    "azure": "Azure",
    "postgres": "Postgres",
    "mysql": "MySQL",
    "local": "Local",
}


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


from fluid_build.providers.datamesh_manager._contract_body import sendable
from fluid_build.providers.datamesh_manager._ids import (
    dmm_product_id,
    needs_existing_ids,
    with_dmm_product_ids,
)
from fluid_build.providers.datamesh_manager._lifecycle import (
    PUBLISH_STATUSES,
    ProductRetiredError,
    product_status,
    promotion_blocker,
    set_product_status,
    status_to_send,
)
from fluid_build.providers.datamesh_manager._odps_helpers import (
    ensure_odps_archetype_custom_property,
)
from fluid_build.providers.datamesh_manager._publish_flow import (
    _PublishFlowMixin,
    drop_unresolved_port_contract_ids,
    output_port_contract_ids,
)


class DataMeshManagerProvider(_PublishFlowMixin, BaseProvider):
    """Publish FLUID contracts to **Entropy Data / Data Mesh Manager**.

    The provider maps a FLUID contract to the Entropy Data
    ``PUT /api/dataproducts/{id}`` shape and, optionally, creates
    a companion data contract via ``PUT /api/datacontracts/{id}``.

    It also auto-creates teams when they don't exist yet.
    """

    # Class-level name — used by the auto-discovery registry.
    name: str = "datamesh-manager"
    DATA_PRODUCT_SPEC_DPS = _DEFAULT_DPS_SPECIFICATION
    DATA_PRODUCT_SPEC_ODPS = _DEFAULT_ODPS_SPECIFICATION

    # ---- lifecycle --------------------------------------------------------

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        odps_lineage_mode: Optional[str] = None,
        auto_approve_access: Optional[bool] = None,
        logger: Optional[logging.Logger] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.name = "datamesh-manager"
        self._log = logger or LOG

        self.api_key = api_key or os.getenv("DMM_API_KEY", "")
        self.api_url = self._normalize_api_url(
            api_url or os.getenv("DMM_API_URL", _DEFAULT_API_URL)
        )
        self.odps_lineage_mode = self._normalize_odps_lineage_mode(
            odps_lineage_mode or os.getenv("DMM_ODPS_LINEAGE_MODE", _DEFAULT_ODPS_LINEAGE_MODE)
        )
        self.auto_approve_access = self._normalize_bool(
            auto_approve_access,
            env_value=os.getenv("DMM_AUTO_APPROVE_ACCESS"),
            default=False,
        )

        self._session_instance: Optional[HttpClient] = None

    # ---- BaseProvider abstract methods ------------------------------------

    def plan(
        self, contract: Any, out: Any = None, fmt: str = "yaml", **kw: Any
    ) -> List[Dict[str, Any]]:
        """Return a preview of what *apply* would PUT to Entropy Data."""
        data_product_specification: Optional[str] = kw.get("data_product_specification")
        provider_hint: Optional[str] = kw.get("provider_hint")
        contracts = contract if isinstance(contract, list) else [contract]
        actions: List[Dict[str, Any]] = []
        for c in contracts:
            dp = self._to_data_product(
                c,
                data_product_specification=self._resolve_data_product_specification(
                    data_product_specification,
                    provider_hint=provider_hint,
                ),
            )
            actions.append(
                {
                    "action": "PUT",
                    "url": f"{self.api_url}/api/dataproducts/{dp['id']}",
                    "payload": dp,
                }
            )
        return actions

    def apply(self, contract: Any, out: Any = None, fmt: str = "yaml", **kw: Any) -> Dict[str, Any]:
        """Publish one or many FLUID contracts as data products.

        Keyword Args
        -------------
        dry_run : bool
            Preview the API call without sending it.
        team_id : str | None
            Override the team id derived from the contract owner.
        create_team : bool
            Auto-create the team if it doesn't exist (default True).
        publish_contract : bool
            Also publish a companion data contract (default False).
        contract_format : str
            ``"odcs"`` (default) or ``"dcs"`` for the companion data contract.
        status : str | None
            ``"draft"`` or ``"active"`` to manage the product's lifecycle: that status is
            sent over the contract's own, a draft never demotes a product Entropy holds as
            active, and a retired product is refused (:class:`ProductRetiredError`).
            ``None`` (default) sends the contract's own status and changes nothing else.
        held_product_ids : Collection[str] | None
            The product ids Entropy holds, when the caller already read them (a batch reads
            the list once). ``None`` reads them here, when an upstream id needs them.
        odcs_version : str | None
            The ODCS version of the per-port contracts ``publish_contract`` sends
            (``"v3.2.0"`` adds the Iceberg server type). ``None`` (default) is v3.1.0.
        """
        dry_run: bool = kw.get("dry_run", False)
        team_id: Optional[str] = kw.get("team_id")
        create_team: bool = kw.get("create_team", True)
        publish_contract_flag: bool = kw.get("publish_contract", False)
        contract_format: str = kw.get("contract_format", self.CONTRACT_FORMAT_ODCS)
        provider_hint: Optional[str] = kw.get("provider_hint")
        data_product_specification: Optional[str] = kw.get("data_product_specification")
        validate_generated_contracts: bool = kw.get("validate_generated_contracts", False)
        validation_mode: str = kw.get("validation_mode", "warn")
        odps_lineage_mode: Optional[str] = kw.get("odps_lineage_mode")
        auto_approve_access: Optional[bool] = kw.get("auto_approve_access")
        status: Optional[str] = kw.get("status")
        held_product_ids: Optional[Collection[str]] = kw.get("held_product_ids")
        odcs_version: Optional[str] = kw.get("odcs_version")

        self._require_api_key()

        contracts = contract if isinstance(contract, list) else [contract]
        results: List[Dict[str, Any]] = []

        for c in contracts:
            result = self._publish_one(
                c,
                dry_run=dry_run,
                team_id_override=team_id,
                create_team=create_team,
                publish_contract=publish_contract_flag,
                contract_format=contract_format,
                data_product_specification=self._resolve_data_product_specification(
                    data_product_specification,
                    provider_hint=provider_hint,
                ),
                validate_generated_contracts=validate_generated_contracts,
                validation_mode=validation_mode,
                odps_lineage_mode=odps_lineage_mode,
                auto_approve_access=auto_approve_access,
                status=status,
                held_product_ids=held_product_ids,
                odcs_version=odcs_version,
            )
            results.append(result)

        if len(results) == 1:
            return results[0]
        return {"published": len(results), "results": results}

    def capabilities(self) -> Dict[str, bool]:
        return {
            "plan": True,
            "apply": True,
            "export": False,
            "validate_contract": False,
            "verify": True,
        }

    @staticmethod
    def _normalize_bool(
        value: Optional[bool],
        *,
        env_value: Optional[str] = None,
        default: bool = False,
    ) -> bool:
        if value is not None:
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "on"}
        if env_value is None:
            return default
        return str(env_value).strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _normalize_api_url(value: str) -> str:
        url = str(value or _DEFAULT_API_URL).strip().rstrip("/")
        try:
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
        except ValueError as exc:
            # urlparse raises on a malformed bracketed host (``http://[::1]\@x``,
            # ``http://[not-an-ip]``); that is a bad setting, not a crash. The URL is not
            # echoed: it can carry userinfo.
            raise ProviderError(
                f"Invalid Data Mesh Manager API URL: it does not parse ({exc}). "
                "Set DMM_API_URL to an http(s) URL."
            ) from exc
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            # Scheme only: the URL can carry userinfo (a user and password before ``@``).
            raise ProviderError(
                f"Invalid Data Mesh Manager API URL (scheme {parsed.scheme or 'none'!r}, "
                f"{'a' if parsed.netloc else 'no'} host). Expected an http(s) URL in "
                "DMM_API_URL."
            )

        allow_insecure = str(os.getenv("DMM_ALLOW_INSECURE_HTTP", "")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if parsed.scheme == "http" and host not in _LOCAL_HTTP_HOSTS and not allow_insecure:
            raise ProviderError(
                "Refusing to send DMM credentials over plain HTTP to a non-local host "
                f"({host!r}). Use https:// or set DMM_ALLOW_INSECURE_HTTP=true intentionally."
            )
        return url

    def _redact_error_body(self, body: str) -> str:
        """An error body cut to 500 characters, with the configured key masked wherever the
        server echoed it (a ``401`` that quotes the key it was sent) and every key-shaped pair
        and token masked as well. The key goes first and from a longer read than the cut leaves,
        so one that straddles the cut is not shown in part."""
        redacted = body[:4000]
        key = (self.api_key or "").strip()
        if key:
            redacted = redacted.replace(key, "***REDACTED***")
        for pattern in _SECRET_ERROR_PATTERNS:
            if pattern.groups >= 3:
                redacted = pattern.sub(r"\1\2***REDACTED***", redacted)
            else:
                redacted = pattern.sub("***REDACTED***", redacted)
        return redacted[:500]

    @staticmethod
    def _normalize_odps_lineage_mode(value: Optional[str]) -> str:
        """Return the deterministic ODPS lineage strategy for DMM payloads."""
        raw = str(value or _DEFAULT_ODPS_LINEAGE_MODE).strip().lower()
        mode = _ODPS_LINEAGE_MODE_ALIASES.get(raw)
        if not mode:
            allowed = ", ".join(sorted({"contract", "source-system"}))
            raise ProviderError(
                f"Invalid DMM ODPS lineage mode {value!r}. Expected one of: {allowed}."
            )
        return mode

    # ---- extra public methods ---------------------------------------------

    def verify(self, product_id: str) -> Dict[str, Any]:
        """GET a data product by *product_id*.  Returns the JSON body."""
        self._require_api_key()
        resp = self._request("GET", f"/api/dataproducts/{product_id}")
        return resp.json()

    def delete(self, product_id: str) -> bool:
        """DELETE a data product.  Returns True on success."""
        self._require_api_key()
        resp = self._request("DELETE", f"/api/dataproducts/{product_id}")
        return resp.status_code in (200, 204)

    def promote_product(self, product_id: str, *, dry_run: bool = False) -> Dict[str, Any]:
        """Promote a draft data product to active: ``GET`` it, set its status, ``PUT`` it back.

        The body goes back as Entropy returned it with only the status changed, so nothing
        else about the product moves (the same read-modify-write the contract retirement
        uses). Returns ``{"product_id", "outcome", "from", ...}``: ``outcome`` is
        ``"promoted"``, or ``"skipped"`` with a ``reason`` when the product is already active,
        deprecated or retired (see :func:`_lifecycle.promotion_blocker`). With ``dry_run`` it
        reads the product and says ``"would-promote"``, writing nothing. Raises
        :class:`ProviderError` when the product does not exist or cannot be read or written.
        """
        self._require_api_key()
        path = f"/api/dataproducts/{quote(product_id, safe='')}"
        found, body = self._read_json_or_none(path)
        if found is False:
            raise ProviderError(
                f"Data product {product_id!r} is not in Entropy Data: publish it first "
                "(fluid datamesh-manager publish --status draft)."
            )
        if not found or not isinstance(body, dict):
            raise ProviderError(
                f"Could not read data product {product_id!r} from Entropy Data; "
                "see the warning above for the cause."
            )
        current = product_status(body)
        blocker = promotion_blocker(current)
        if blocker:
            return {
                "product_id": product_id,
                "outcome": "skipped",
                "from": current,
                "reason": blocker,
            }
        if dry_run:
            return {"product_id": product_id, "outcome": "would-promote", "from": current}
        promoted = copy.deepcopy(body)
        set_product_status(promoted, "active")
        self._request("PUT", path, json_body=promoted)
        self._log.info("Promoted data product %s: %s -> active", product_id, current)
        return {
            "product_id": product_id,
            "outcome": "promoted",
            "from": current,
            "url": f"{self.api_url}/dataproducts/{product_id}",
        }

    def list_products(self) -> List[Dict[str, Any]]:
        """GET all data products, every page (Entropy pages the list at 1000)."""
        self._require_api_key()
        products: List[Dict[str, Any]] = []
        seen: set = set()
        for page in range(_MAX_PRODUCT_PAGES):
            resp = self._request("GET", f"/api/dataproducts?p={page}")
            try:
                batch = resp.json()
            except ValueError as exc:  # a 200 that is not JSON (a proxy's page, say)
                raise ProviderError(
                    "Entropy Data answered the product list with something that is not JSON"
                ) from exc
            if not isinstance(batch, list):
                if page == 0:
                    return batch
                # A later page that is not a list means the list was not read whole; handing
                # back the pages before it would read as every product the server holds.
                raise ProviderError(
                    f"Entropy Data answered page {page} of the product list with something "
                    "other than a list"
                )
            fresh = [p for p in batch if not (isinstance(p, dict) and str(p.get("id")) in seen)]
            products.extend(fresh)
            seen.update(str(p.get("id")) for p in fresh if isinstance(p, dict))
            # A short page is the last; a page with nothing new means the server
            # does not page (it ignores ``p``), so asking again would repeat it.
            if len(batch) < _PRODUCT_PAGE_SIZE or not fresh:
                break
        return products

    def held_products(self) -> Optional[Dict[str, Optional[str]]]:
        """``{product id: status}`` for every product Entropy holds, or ``None`` when the list
        cannot be read. One paged read; the status is ``None`` where the list carries none."""
        try:
            products = self.list_products()
        except Exception as exc:  # noqa: BLE001 — only informs how upstream ids are spelled
            self._log.warning("Could not list data products: %s", exc)
            return None
        if not isinstance(products, list):
            return None
        return {
            str(p["id"]): product_status(p) for p in products if isinstance(p, dict) and p.get("id")
        }

    def _held_product_ids(self) -> Optional[set]:
        """The product ids Entropy holds, or ``None`` when they cannot be read."""
        held = self.held_products()
        return None if held is None else set(held)

    def list_teams(self) -> List[Dict[str, Any]]:
        """GET all teams."""
        self._require_api_key()
        resp = self._request("GET", "/api/teams")
        return resp.json()

    def publish_data_contract(
        self,
        fluid: Mapping[str, Any],
        product_id: Optional[str] = None,
        *,
        fmt: str = "odcs",
    ) -> Dict[str, Any]:
        """Publish a FLUID contract as a data contract to Entropy Data.

        Public convenience method wrapping the internal helper.

        Parameters
        ----------
        fmt : str
            ``"odcs"`` (default) or ``"dcs"``.
        """
        self._require_api_key()
        fluid = sendable(fluid)
        pid = product_id or self._extract_id(fluid)
        return self._publish_data_contract_internal(fluid, pid, fmt=fmt)

    def publish_test_results(
        self,
        report: Any,
        *,
        publish_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST test results to ``/api/test-results``.

        Compatible with the Entropy Data / Data Mesh Manager test-results
        endpoint used by DCCLI's ``--publish`` flag.

        Parameters
        ----------
        report : ValidationReport
            The validation report from ``fluid test``.
        publish_url : str, optional
            Full URL to POST to.  Defaults to ``{api_url}/api/test-results``.
        """
        self._require_api_key()

        url = (
            self._normalize_api_url(publish_url)
            if publish_url
            else f"{self.api_url}/api/test-results"
        )

        # Build payload compatible with Entropy Data test-results API
        issues = getattr(report, "issues", [])
        results: List[Dict[str, Any]] = []
        for issue in issues:
            results.append(
                {
                    "check": getattr(issue, "category", "unknown"),
                    "severity": getattr(issue, "severity", "info"),
                    "message": getattr(issue, "message", ""),
                    "path": getattr(issue, "path", ""),
                    "result": "failed" if getattr(issue, "severity", "") == "error" else "passed",
                }
            )

        # If there are no issues, report a single "passed" result
        checks = getattr(report, "checks", [])
        skipped = sum(1 for c in checks if c.not_checked)
        empty = sum(1 for c in checks if getattr(c, "nothing_to_measure", False) is True)
        if not results:
            results.append(
                {
                    "check": "all",
                    "severity": "info",
                    "message": (
                        "No check failed; "
                        + " and ".join(
                            part
                            for part, count in (
                                (f"{skipped} rule(s) were not checked", skipped),
                                (f"{empty} rule(s) had nothing to measure", empty),
                            )
                            if count
                        )
                        if skipped or empty
                        else "All checks passed"
                    ),
                    "path": "",
                    "result": "passed",
                }
            )

        payload: Dict[str, Any] = {
            "dataContractId": getattr(report, "contract_id", "unknown"),
            "dataContractVersion": getattr(report, "contract_version", "1.0.0"),
            "result": "passed" if getattr(report, "is_valid", lambda: True)() else "failed",
            "timestamp": getattr(
                report, "validation_time", datetime.now(timezone.utc).replace(tzinfo=None)
            ).isoformat(),
            "duration": getattr(report, "duration", 0.0),
            "checks": {
                "passed": getattr(report, "checks_passed", 0),
                "failed": getattr(report, "checks_failed", 0),
            },
            "results": results,
        }

        self._log.debug("POST %s — %d result(s)", url, len(results))

        try:
            resp = self._session().request(
                "POST",
                url,
                headers=self._headers(),
                json=payload,
                timeout=_TIMEOUT,
            )
        except Exception as exc:
            raise ProviderError(f"Failed to publish test results to {url}: {exc}") from exc

        if resp.status_code >= 400:
            body = self._redact_error_body(resp.text)
            raise ProviderError(f"Test results publish failed (HTTP {resp.status_code}): {body}")

        self._log.info("Published test results to %s (HTTP %s)", url, resp.status_code)
        return {
            "success": True,
            "status_code": resp.status_code,
            "url": url,
        }

    # ---- publish pipeline -------------------------------------------------

    def _publish_one(
        self,
        fluid: Mapping[str, Any],
        *,
        dry_run: bool = False,
        team_id_override: Optional[str] = None,
        create_team: bool = True,
        publish_contract: bool = False,
        contract_format: str = "odcs",
        data_product_specification: Optional[str] = None,
        validate_generated_contracts: bool = False,
        validation_mode: str = "warn",
        odps_lineage_mode: Optional[str] = None,
        auto_approve_access: Optional[bool] = None,
        status: Optional[str] = None,
        held_product_ids: Optional[Collection[str]] = None,
        odcs_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        if status is not None and status not in PUBLISH_STATUSES:
            raise ProviderError(
                f"Invalid product status {status!r}: expected one of "
                f"{', '.join(PUBLISH_STATUSES)}. A retired product is never sent."
            )
        fluid = sendable(fluid)
        # One spelling of every product id, this one's and its upstreams' (Entropy ids
        # are case-sensitive): see ``_ids.with_dmm_product_ids``.
        if held_product_ids is None and not dry_run and needs_existing_ids(fluid):
            held_product_ids = self._held_product_ids()
        fluid = with_dmm_product_ids(fluid, held_product_ids)
        dp = self._to_data_product(
            fluid,
            data_product_specification=data_product_specification,
        )
        product_id = dp.get("id") or self._extract_id(fluid)
        if status is not None:
            set_product_status(dp, status)

        # Refuse a contract-id collision before anything is sent or previewed.
        # The same contract-level check the exporters call, by the same helper
        # — not the per-expose ODCS render's own, because
        # :meth:`_preview_odcs_per_expose` and
        # :meth:`_publish_odcs_per_expose` catch whatever that render raises
        # and carry on, so a collision would come out as a skipped contract
        # and a published product referencing a contract id nothing was PUT
        # under. The derived half of the id is scoped to the product this
        # publish is writing, which is the id its companion ODCS contracts are
        # PUT under and need not be the contract's own.
        collision = contract_id_collision(fluid, product_id=product_id)
        if collision:
            raise ProviderError(collision)

        is_odps_payload = self._is_odps_payload(dp)
        lineage_mode = self._normalize_odps_lineage_mode(
            odps_lineage_mode or self.odps_lineage_mode
        )
        use_source_system_fallback = lineage_mode == "source-system"
        approve_access = self._normalize_bool(
            auto_approve_access,
            env_value=os.getenv("DMM_AUTO_APPROVE_ACCESS"),
            default=self.auto_approve_access,
        )

        # Resolve team
        tid = team_id_override or self._derive_team_id(fluid)
        if is_odps_payload:
            team_obj = dp.get("team")
            if not isinstance(team_obj, dict):
                team_obj = {}
            # The slugified team id (``tid``) must always win. ``_to_data_product_odps``
            # already sets ``team["name"]`` to the raw display name (e.g. "Customer
            # Platform"), so ``setdefault`` here would be a no-op and the un-slugified
            # name would reach the wire — Entropy/DMM then rejects the publish with
            # HTTP 422 "Could not find team by id '<display name>'".
            team_obj["name"] = tid
            dp["team"] = team_obj
            self._ensure_odps_output_port_display_names(dp, fluid)
            # Product consumes stay ODPS input ports: Entropy draws a
            # product -> product edge from ``inputPorts[].contractId`` alone
            # (status ``declared``) and merges it with an approved Access
            # agreement for the same pair. Lineage carried only by Access
            # agreements is missing across teams, where an agreement stays
            # ``requested``.
            self._ensure_odps_input_port_contract_ids(dp, fluid)
            self._ensure_odps_input_port_source_system_custom_property(
                dp,
                fluid,
                default_from_reference=use_source_system_fallback,
            )
            # Overlay: the ``sourceSystemId`` / ``type`` custom properties
            # Entropy links an input port to its SourceSystem by. Wire payload
            # only; the standalone ODPS export keeps the spec's own shape.
            self._promote_input_port_native_source_system_fields(dp, fluid)
            # Entropy reads the archetype from ``customProperties[type]``; without
            # it every product shows as a plain "Data Product".
            ensure_odps_archetype_custom_property(dp, fluid)
        else:
            dp["teamId"] = tid

        # Wire contract references on output ports when publishing companion
        # contracts. The id must match the one the companion ODCS contract is
        # PUT under, which is whatever
        # :func:`~fluid_build.util.contract.expose_contract_id_for_ref`
        # resolves — the id the expose pins or an import recorded, else the
        # derived ``{product_id}.{expose_id}``. Deriving it here unconditionally
        # overwrote a pinned contractId on the wire, so the published product
        # referenced a contract id that nothing was published under.
        if publish_contract:
            for port in dp.get("outputPorts", []):
                if is_odps_payload:
                    expose_ref = port.get("name") or port.get("id")
                    resolved_id = (
                        expose_contract_id_for_ref(fluid, expose_ref, product_id=product_id)
                        if expose_ref
                        else None
                    )
                    if resolved_id:
                        port["contractId"] = resolved_id
                else:
                    # The legacy DPS 0.0.1 payload spells the same reference
                    # ``dataContractId``, and it points at the same companion
                    # ODCS contract, published under the same resolved id — so
                    # it resolves the same way or the DPS payload references a
                    # contract id nothing was published under.
                    if not port.get("dataContractId") and port.get("id"):
                        port["dataContractId"] = (
                            expose_contract_id_for_ref(fluid, port["id"], product_id=product_id)
                            or f"{product_id}.{port['id']}"
                        )

        if dry_run:
            result: Dict[str, Any] = {
                "dry_run": True,
                "method": "PUT",
                "url": f"{self.api_url}/api/dataproducts/{product_id}",
                "payload": dp,
            }
            if status is not None:
                result["status"] = status
                # A dry run makes no call, so it cannot read what Entropy holds.
                result["status_note"] = (
                    "On publish, a status only moves forward: draft never demotes a product "
                    "Entropy holds as active, a deprecated product keeps its status, and a "
                    "retired product is refused."
                )
            access_previews = self._preview_access_agreements(
                fluid,
                product_id,
                auto_approve_access=approve_access,
            )
            if access_previews:
                result["access_agreements"] = access_previews
            # A dry run makes no call, so it cannot list them; say that it would.
            result["stale_access_agreements"] = (
                "On publish, Access agreements forge made earlier for consumes this "
                "contract no longer has are cancelled (POST /api/access/{id}/cancel)."
            )
            if is_odps_payload:
                result["odps_lineage_mode"] = lineage_mode
            # Also preview per-expose ODCS contracts so the caller can inspect them
            if publish_contract:
                result["odcs_contracts"] = self._preview_odcs_per_expose(
                    fluid, product_id, odcs_version=odcs_version
                )
            result["stale_contracts"] = (
                "On publish, contracts in this product's namespace that its output ports "
                "named before and no longer do are retired (status: retired), and an output "
                "port drops a contractId that names a contract Entropy does not have."
            )
            return result

        # What the product named before this publish: the contracts it no longer names
        # are retired below, and (with a managed status) its status decides what is sent.
        existing_product = self._existing_product(product_id, must_read=status is not None)
        status_kept: Optional[str] = None
        if status is not None:
            current = product_status(existing_product)
            if current == "retired":
                # Before any side effect (team, source systems, contracts): a retired
                # product stays retired, so nothing is sent for it.
                raise ProductRetiredError(product_id)
            to_send = status_to_send(status, current)
            if to_send != status:
                set_product_status(dp, to_send)
                status_kept = to_send

        # Ensure team exists
        if create_team:
            self._ensure_team(fluid, tid)

        if is_odps_payload:
            # SourceSystem entities are upserted only for explicitly
            # authored ``consumes[].sourceSystem`` fields. Product-to-product
            # references stay out of the SourceSystem table — that lineage
            # flows through Access agreements.
            self._ensure_source_systems(
                fluid,
                tid,
            )

        # One ODCS data contract per expose, BEFORE the product, as the registrar
        # does: an output port may then name only a contract that landed. The product
        # used to go first, so a contract that failed to render, PUT or validate left
        # its port naming nothing.
        odcs_results: Optional[List[Dict[str, Any]]] = None
        if publish_contract:
            odcs_results = self._publish_odcs_per_expose(
                fluid,
                product_id,
                validate_generated_contracts=validate_generated_contracts,
                validation_mode=validation_mode,
                odcs_version=odcs_version,
            )
        sent_contract_ids = {
            str(r["contract_id"])
            for r in odcs_results or []
            if r.get("success") and r.get("contract_id")
        }

        # Both formats; the DPS payload spells the reference ``dataContractId``.
        # A port names only a contract this publish sent or Entropy already has.
        dropped_contract_ids = drop_unresolved_port_contract_ids(
            dp,
            sent_contract_ids,
            self._contract_exists,
            key="contractId" if is_odps_payload else "dataContractId",
        )
        for contract_id in dropped_contract_ids:
            self._log.warning(
                "Output port contract %s did not land in Entropy (%s); the port goes "
                "out without a contractId.",
                contract_id,
                "its publish failed" if publish_contract else "--with-contract sends it",
            )

        # PUT data product
        resp = self._request("PUT", f"/api/dataproducts/{product_id}", json_body=dp)
        self._log.info("Published data product %s (%s)", product_id, resp.status_code)

        result = {
            "success": True,
            "product_id": product_id,
            "team_id": tid,
            "status_code": resp.status_code,
            "url": f"{self.api_url}/dataproducts/{product_id}",
        }
        if is_odps_payload:
            result["odps_lineage_mode"] = lineage_mode
        if status is not None:
            result["status"] = status_kept or status
            if status_kept:
                result["status_kept"] = status_kept
        if odcs_results is not None:
            result["odcs_contracts"] = odcs_results

        access_results = self._publish_access_agreements(
            fluid,
            product_id,
            auto_approve_access=approve_access,
            known_product_ids=held_product_ids,
        )
        if access_results:
            result["access_agreements"] = access_results
        cancelled = self._cancel_stale_access_agreements(
            product_id, {str(a["id"]) for a in self._build_access_agreements(fluid, product_id)}
        )
        if cancelled:
            result["cancelled_access_agreements"] = cancelled

        keep_ids = set(output_port_contract_ids(dp)) | sent_contract_ids
        retired = self._retire_stale_contracts(product_id, existing_product, keep_ids)
        if retired:
            result["retired_contracts"] = sorted(retired)
        if dropped_contract_ids:
            result["unresolved_contract_ids"] = dropped_contract_ids

        return result

    # ---- Access agreements / product-to-product lineage --------------------

    def _to_data_product_odps(self, fluid: Mapping[str, Any]) -> Dict[str, Any]:
        """Map FLUID contract to ODPS data product shape for Entropy Data.

        Uses the ODPS-Bitol provider model expected by Entropy Data when
        organizations are configured as ODPS-only.
        """
        try:
            from fluid_build.providers.odps_standard import OdpsStandardProvider
        except ImportError as exc:
            raise ProviderError(
                "OdpsStandardProvider is required for ODPS data product publish.\n"
                "Ensure fluid_build.providers.odps_standard is installed."
            ) from exc

        odps_provider = OdpsStandardProvider()
        odps_payload = odps_provider.render(self._normalize_fluid_for_odps_standard(fluid))

        # Ensure deterministic id shape compatible with DMM path routing.
        odps_payload["id"] = self._extract_id(fluid)
        odps_payload.setdefault("kind", "DataProduct")

        return odps_payload

    # ── ODPS-shape helpers — physically extracted ────────────────
    # The four static helpers below (``_normalize_fluid_for_odps_standard``,
    # ``_is_odps_spec``, ``_is_odps_payload``,
    # ``_ensure_odps_output_port_display_names``) lived inline at
    # ~70 LOC. They moved to ``_odps_helpers.py`` and are bound as
    # staticmethods here so existing call sites
    # (``self._is_odps_payload(...)``) keep resolving without
    # behaviour change. Tests that patched
    # ``DataMeshManagerProvider._is_odps_spec`` etc. still work
    # because the binding is on the class.
    from ._odps_helpers import (  # noqa: I001
        ensure_odps_output_port_display_names as _ensure_odps_output_port_display_names_impl,
        is_odps_payload as _is_odps_payload_impl,
        is_odps_spec as _is_odps_spec_impl,
        normalize_fluid_for_odps_standard as _normalize_fluid_for_odps_standard_impl,
    )

    _normalize_fluid_for_odps_standard = staticmethod(_normalize_fluid_for_odps_standard_impl)
    _is_odps_spec = staticmethod(_is_odps_spec_impl)
    _is_odps_payload = staticmethod(_is_odps_payload_impl)
    _ensure_odps_output_port_display_names = staticmethod(
        _ensure_odps_output_port_display_names_impl
    )

    def _resolve_data_product_specification(
        self,
        value: Optional[str],
        *,
        provider_hint: Optional[str] = None,
    ) -> str:
        """Resolve outgoing dataProductSpecification.

        Resolution order:
        1) explicit value
        2) DPS provider hint (``dps``) — selects the legacy
           DataProductSpecification ``0.0.1`` shape
        3) default ODPS (``odps``)

        The default switched from ``DPS 0.0.1`` to ODPS in 2026-05.
        Rationale: Entropy / Data Mesh Manager has migrated to
        ODPS-only on the server side and rejects ``dps`` payloads
        with ``HTTP 400`` (``Specification type 'dps' is not supported
        in this organization. Supported types: odps``). The catalog
        provider path (``fluid publish --target datamesh-manager``)
        already auto-falls-back to ODPS via
        ``_should_retry_with_odps``; this default brings the direct
        CLI path (``fluid datamesh-manager publish``) into line so
        both surfaces produce ODPS by default. Callers that still
        need the legacy DPS shape pass ``data_product_specification
        ='0.0.1'`` (or ``provider_hint='dps'``).
        """
        if value:
            return str(value).strip()

        hint = str(provider_hint or "").strip().lower()
        if hint in {"odps", "opds"}:
            return self.DATA_PRODUCT_SPEC_ODPS
        if hint == "dps":
            return self.DATA_PRODUCT_SPEC_DPS

        return self.DATA_PRODUCT_SPEC_ODPS

    # ── More ODPS helpers — extracted ───────────────────────────
    # Three more static helpers
    # (``_ensure_odps_input_port_contract_ids``,
    # ``_ensure_odps_input_port_source_system_custom_property``,
    # ``_promote_input_port_native_source_system_fields``) moved to
    # ``_odps_helpers.py``.
    from ._odps_helpers import (  # noqa: I001
        ensure_odps_input_port_contract_ids as _ensure_odps_input_port_contract_ids_impl,
        ensure_odps_input_port_source_system_custom_property as _ensure_odps_input_port_source_system_custom_property_impl,
        promote_input_port_native_source_system_fields as _promote_input_port_native_source_system_fields_impl,
    )

    _ensure_odps_input_port_contract_ids = staticmethod(_ensure_odps_input_port_contract_ids_impl)
    _ensure_odps_input_port_source_system_custom_property = staticmethod(
        _ensure_odps_input_port_source_system_custom_property_impl
    )
    _promote_input_port_native_source_system_fields = staticmethod(
        _promote_input_port_native_source_system_fields_impl
    )

    # ---- port mapping -----------------------------------------------------

    def _map_input_ports(self, fluid: Mapping[str, Any]) -> List[Dict[str, Any]]:
        ports: List[Dict[str, Any]] = []
        for expect in fluid.get("expects", []):
            port: Dict[str, Any] = {
                "id": expect.get("id", str(uuid.uuid4())),
                "name": expect.get("name") or expect.get("id", "input"),
                "description": description_text(expect.get("description")),
            }
            provider = self._extract_provider(expect)
            if provider:
                port["type"] = _PROVIDER_TYPE_MAP.get(provider.lower(), provider.title())

            # Source system link
            source_system = expect.get("source_system") or expect.get("sourceSystem")
            if source_system:
                port["sourceSystemId"] = source_system

            # Location
            location = self._resolve_location(expect, provider)
            if location:
                port["location"] = location

            # Tags
            port_tags = list(expect.get("tags", []))
            if provider and provider not in port_tags:
                port_tags.insert(0, provider)
            if port_tags:
                port["tags"] = port_tags

            ports.append(port)
        return ports

    def _map_output_ports(
        self, fluid: Mapping[str, Any], product_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        ports: List[Dict[str, Any]] = []
        for expose in fluid.get("exposes", []):
            expose_id = expose.get("id", expose.get("exposeId", str(uuid.uuid4())))
            port: Dict[str, Any] = {
                "id": expose_id,
                "name": expose.get("name") or expose.get("title") or expose_id,
                "description": description_text(expose.get("description")),
            }

            # Lifecycle status from expose (default to "active")
            lifecycle = expose.get("lifecycle", {})
            port["status"] = _STATUS_MAP.get(
                str(lifecycle.get("state", "active")).lower(), "active"
            )

            # Link output port to its per-expose ODCS data contract. Through
            # the one resolution, so the reference is the id that contract is
            # actually published under — the one the expose pins or an ODPS
            # import recorded, else the derived ``{product_id}.{expose_id}``.
            if product_id:
                port["dataContractId"] = (
                    expose_contract_id(fluid, expose, expose_id=expose_id, product_id=product_id)
                    or f"{product_id}.{expose_id}"
                )

            provider = self._extract_provider(expose)
            if provider:
                port["type"] = _PROVIDER_TYPE_MAP.get(provider.lower(), provider.title())

            # Server object — the DPS schema expects a structured server block,
            # not a flat location string.
            server = self._build_server_object(expose, provider)
            if server:
                port["server"] = server

            # Links (schema, catalog, etc.)
            port_links = expose.get("links", {})
            if isinstance(port_links, dict) and port_links:
                port["links"] = port_links

            # PII detection
            schema = expose.get("schema", expose.get("contract", {}).get("schema", {}))
            fields = schema.get("fields", []) if isinstance(schema, dict) else []
            if isinstance(fields, list):
                port["containsPii"] = any(
                    "pii" in str(f.get("classification", "")).lower()
                    or f.get("pii", False)
                    or "pii" in str(f.get("tags", "")).lower()
                    for f in fields
                )
            else:
                port["containsPii"] = False

            # Tags
            port_tags = list(expose.get("tags", []))
            if provider and provider not in port_tags:
                port_tags.insert(0, provider)
            if port_tags:
                port["tags"] = port_tags

            # Custom
            custom = expose.get("custom", {})
            if isinstance(custom, dict) and custom:
                port["custom"] = custom

            ports.append(port)
        return ports

    # ── Output-port + provider extraction helpers — extracted ──
    # Five staticmethod helpers (~280 LOC) moved to
    # ``_payload_builders.py``. Bound here as staticmethods so
    # existing call sites (``self._build_server_object(...)``) keep
    # resolving.
    from ._payload_builders import (  # noqa: I001
        _build_server_object as _build_server_object_impl,
        _extract_custom as _extract_custom_impl,
        _extract_links as _extract_links_impl,
        _extract_provider as _extract_provider_impl,
        _resolve_location as _resolve_location_impl,
    )

    _build_server_object = staticmethod(_build_server_object_impl)
    _extract_provider = staticmethod(_extract_provider_impl)
    _resolve_location = staticmethod(_resolve_location_impl)
    _extract_links = staticmethod(_extract_links_impl)
    _extract_custom = staticmethod(_extract_custom_impl)

    # ---- data contracts ---------------------------------------------------

    # Supported data contract output formats.
    CONTRACT_FORMAT_ODCS = "odcs"
    CONTRACT_FORMAT_DCS = "dcs"

    def _publish_data_contract_internal(
        self,
        fluid: Mapping[str, Any],
        product_id: str,
        *,
        fmt: str = "odcs",
    ) -> Dict[str, Any]:
        """Publish a companion data contract to ``PUT /api/datacontracts/{id}``.

        Parameters
        ----------
        fluid : Mapping
            The parsed FLUID contract.
        product_id : str
            The parent data product id.
        fmt : str
            ``"odcs"`` (default) — Open Data Contract Standard v3.1.0.
            ``"dcs"``  — Data Contract Specification 0.9.3 (deprecated,
            removal after 2026-12-31).
        """
        if fmt == self.CONTRACT_FORMAT_DCS:
            dc = self._build_data_contract_dcs(fluid, product_id)
        else:
            dc = self._build_data_contract_odcs(fluid, product_id)

        contract_id = dc["id"]
        resp = self._request("PUT", f"/api/datacontracts/{contract_id}", json_body=dc)
        self._log.info(
            "Published data contract %s (format=%s, HTTP %s)",
            contract_id,
            fmt,
            resp.status_code,
        )
        return {
            "contract_id": contract_id,
            "format": fmt,
            "status_code": resp.status_code,
            "url": f"{self.api_url}/datacontracts/{contract_id}",
        }

    # ---- ODCS v3.1.0 (primary / recommended) ----------------------------

    # ── Data-contract builders (ODCS + DCS) — extracted ────────
    # ~340 LOC of pure dict builders moved to
    # ``_contract_builders.py``. The instance methods below are
    # thin wrappers that pass ``self._derive_team_id`` /
    # ``self._extract_provider`` as callables, preserving the
    # public method shape (``provider._build_data_contract_odcs(...)``).
    from ._contract_builders import (  # noqa: I001
        _build_data_contract_dcs as _build_data_contract_dcs_impl,
        _build_data_contract_odcs as _build_data_contract_odcs_impl,
        _odcs_logical_type as _odcs_logical_type_impl,
    )

    # Bind the impls as staticmethods so they don't get passed
    # ``self`` when called via ``self._build_data_contract_*_impl(...)``.
    _odcs_logical_type = staticmethod(_odcs_logical_type_impl)
    _build_data_contract_odcs_impl = staticmethod(_build_data_contract_odcs_impl)
    _build_data_contract_dcs_impl = staticmethod(_build_data_contract_dcs_impl)

    def _build_data_contract_odcs(
        self,
        fluid: Mapping[str, Any],
        product_id: str,
    ) -> Dict[str, Any]:
        return self._build_data_contract_odcs_impl(
            fluid,
            product_id,
            derive_team_id_fn=self._derive_team_id,
            extract_provider_fn=self._extract_provider,
        )

    def _build_data_contract_dcs(
        self,
        fluid: Mapping[str, Any],
        product_id: str,
    ) -> Dict[str, Any]:
        return self._build_data_contract_dcs_impl(
            fluid,
            product_id,
            derive_team_id_fn=self._derive_team_id,
            extract_provider_fn=self._extract_provider,
        )

    @staticmethod
    def _build_team_payload(fluid: Mapping[str, Any], team_id: str) -> Dict[str, Any]:
        """Build a Data Mesh Manager team payload from FLUID owner metadata."""
        owner = fluid.get("owner", fluid.get("metadata", {}).get("owner", {}))
        if not isinstance(owner, Mapping):
            owner = {}

        team: Dict[str, Any] = {
            "id": team_id,
            "name": owner.get("name") or owner.get("team") or team_id,
            "type": owner.get("type") or owner.get("teamType") or "Data Product Team",
        }

        description = owner.get("description")
        if description:
            team["description"] = description

        contact_email = owner.get("email")
        if contact_email:
            team["contactEmail"] = contact_email

        members = owner.get("members")
        if isinstance(members, list) and members:
            team["members"] = members
        elif contact_email:
            team["members"] = [{"emailAddress": contact_email, "role": "Owner"}]

        tags = owner.get("tags")
        if isinstance(tags, list) and tags:
            team["tags"] = tags

        links = owner.get("links")
        if isinstance(links, Mapping) and links:
            team["links"] = dict(links)

        custom = owner.get("custom")
        if isinstance(custom, Mapping) and custom:
            team["custom"] = dict(custom)

        return team

    def _ensure_team(self, fluid: Mapping[str, Any], team_id: str) -> None:
        """Create team via ``PUT /api/teams/{id}`` if it doesn't exist."""
        try:
            resp = self._session().get(
                f"{self.api_url}/api/teams/{team_id}",
                headers=self._headers(),
                timeout=_TIMEOUT,
            )
            if resp.status_code == 200:
                self._log.debug("Team already exists: %s", team_id)
                return
        except Exception:
            pass  # proceed to create

        team = self._build_team_payload(fluid, team_id)

        try:
            resp = self._request("PUT", f"/api/teams/{team_id}", json_body=team)
            self._log.info("Created/updated team %s (%s)", team_id, resp.status_code)
        except ProviderError as exc:
            if team.get("members") and self._is_missing_team_member_error(exc):
                fallback_team = dict(team)
                fallback_team.pop("members", None)
                try:
                    resp = self._request("PUT", f"/api/teams/{team_id}", json_body=fallback_team)
                    self._log.info(
                        "Created/updated team %s without members because this DMM "
                        "server requires users to exist before team membership (%s)",
                        team_id,
                        resp.status_code,
                    )
                    return
                except ProviderError as retry_exc:
                    self._log.warning("Could not create team %s: %s", team_id, retry_exc)
                    return
            self._log.warning("Could not create team %s: %s", team_id, exc)

    @staticmethod
    def _is_missing_team_member_error(exc: ProviderError) -> bool:
        message = str(exc).lower()
        return "/api/teams/" in message and "user " in message and " not found" in message

    def _ensure_source_systems(
        self,
        fluid: Mapping[str, Any],
        team_id: str,
        *,
        default_from_reference: bool = False,
    ) -> None:
        """Upsert SourceSystem entities referenced by ODPS input ports.

        Two contributing surfaces:

        1. ``consumes[].sourceSystem`` (legacy / explicit). Only explicitly
           authored fields become SourceSystem entities — compat mode may
           still inject a ``sourceSystem`` customProperty from an upstream
           product reference to satisfy local CE validation, but creating
           SourceSystem rows for those product IDs causes duplicate graph
           nodes next to the real Access lineage edges.
        2. ``builds[].properties.source`` (Source-Aligned Data Products).
           Each acquisition build's source declares its kind + connection;
           we register one SourceSystem per ``<kind>-<database>`` slug and
           attach the redacted connection metadata as the SourceSystem's
           ``custom`` block. Without this branch, SDPs published to DMM
           appear free-floating with no upstream lineage (gap #2).

        Both branches share a single ``seen`` set so the same source
        system isn't upserted twice when a contract author lists the same
        upstream in both blocks.
        """
        consumes_ports = consumes_to_canonical_ports(fluid, logger=LOG)
        build_ports = builds_to_canonical_input_ports(fluid, logger=LOG)
        seen: set = set()

        for canonical in consumes_ports:
            sys_id = canonical.get("source_system_id")
            if not sys_id or sys_id in seen:
                continue
            seen.add(sys_id)
            self._upsert_source_system(
                sys_id=str(sys_id),
                team_id=team_id,
                kind=canonical.get("kind"),
                redacted_connection=None,
                tags=None,
            )

        for canonical in build_ports:
            sys_id = canonical.get("source_system_id")
            if not sys_id or sys_id in seen:
                continue
            seen.add(sys_id)
            kind = canonical.get("kind")
            self._upsert_source_system(
                sys_id=str(sys_id),
                team_id=team_id,
                kind=kind,
                redacted_connection=canonical.get("source_connection") or None,
                tags=["acquisition", str(kind)] if kind else ["acquisition"],
            )

    def _upsert_source_system(
        self,
        *,
        sys_id: str,
        team_id: str,
        kind: Optional[str] = None,
        redacted_connection: Optional[Mapping[str, Any]] = None,
        tags: Optional[List[str]] = None,
    ) -> None:
        """PUT a SourceSystem entity to DMM (full upsert — replace
        semantics).

        Always PUTs (no GET-then-skip) so newly-added fields like ``type``
        and ``custom`` propagate when the contract evolves. PUT in DMM's
        REST API is idempotent — repeating the same body is safe and
        cheap.

        DMM's SourceSystem schema (per docs.datamesh-manager.com and the
        published gitops example) accepts: ``id, name, owner, type,
        tags, links, custom``. We populate ``type`` from ``kind``
        (postgres / mysql / kafka / s3 / ...) via ``kind_to_dmm_type`` so
        the DMM UI renders the right connector icon, and ``custom`` from
        the ALREADY-REDACTED connection block (host/port/database/schema
        only — no secrets ever).
        """
        body: Dict[str, Any] = {
            "id": sys_id,
            "name": sys_id,
            "owner": team_id,
        }
        if tags:
            body["tags"] = list(tags)
        # ``custom`` is the DMM-native carrier for descriptive metadata
        # (DMM SourceSystem schema has no top-level ``type``; sent values
        # are silently stripped — verified against /openapi.yaml). DMM's
        # lineage UI reads ``custom.type`` to render the connector label
        # on edges — without it, edges default to "API" regardless of the
        # actual source kind. We populate three keys:
        #   - ``type``: TitleCase enum (Postgres, Kafka, ...) for the UI
        #   - ``kind``: lowercase FLUID-canonical (postgres, kafka, ...)
        #   - host/port/database/schema/...: redacted connection details
        # Order matters less than completeness — DMM picks whichever it
        # recognises. NEVER credentials; the caller passed
        # ``redacted_connection`` through ``redact_source_connection``.
        custom: Dict[str, Any] = {}
        dmm_type = kind_to_dmm_type(kind)
        if dmm_type:
            custom["type"] = dmm_type
        if kind:
            custom["kind"] = str(kind)
        if redacted_connection:
            for k, v in redacted_connection.items():
                custom[k] = str(v)
        if custom:
            body["custom"] = custom
        try:
            put_resp = self._request("PUT", f"/api/sourcesystems/{sys_id}", json_body=body)
            self._log.info("Created/updated source system %s (%s)", sys_id, put_resp.status_code)
        except ProviderError as exc:
            self._log.warning("Could not create source system %s: %s", sys_id, exc)

    # ---- id helpers -------------------------------------------------------

    @staticmethod
    def _extract_id(fluid: Mapping[str, Any]) -> str:
        for path in (
            ("id",),
            ("contract", "id"),
            ("metadata", "id"),
            ("metadata", "name"),
            ("name",),
        ):
            node: Any = fluid
            for key in path:
                if isinstance(node, dict):
                    node = node.get(key)
                else:
                    node = None
                    break
            if node and isinstance(node, str):
                # Sanitise: the API needs a valid URL path segment. The same slug
                # is applied to every consumes[].productId (``_ids``), so both ends
                # of an edge spell the product one way.
                return dmm_product_id(node)
        raise ProviderError(
            "FLUID contract is missing a product id.  Set 'id', 'metadata.id', or 'metadata.name'."
        )

    @staticmethod
    def _derive_team_id(fluid: Mapping[str, Any]) -> str:
        owner = fluid.get("owner", fluid.get("metadata", {}).get("owner", {}))
        if isinstance(owner, dict):
            for key in ("team", "name", "id"):
                val = owner.get(key)
                if val and isinstance(val, str):
                    return val.strip().lower().replace(" ", "-")
        return "default-team"

    # ---- HTTP helpers -----------------------------------------------------

    def _session(self) -> HttpClient:
        # Follows redirects, honours the proxy environment and retries 429/5xx on
        # GET/PUT/DELETE (not POST) with exponential backoff -- what the
        # ``requests`` session with a urllib3 ``Retry`` did. See util/http_client.
        if self._session_instance is None:
            from fluid_build.observability.reporter import refuse_foreign_redirect
            from fluid_build.util.http_client import new_client

            # Every request carries ``x-api-key``, which httpx (unlike
            # ``Authorization``) keeps across origins: a redirect is followed
            # only within the API's own origin.
            self._session_instance = new_client(
                response_hooks=[refuse_foreign_redirect],
                retry={
                    "total": 3,
                    "backoff_factor": 0.5,
                    "status_forcelist": [429, 500, 502, 503, 504],
                    "allowed_methods": ["GET", "PUT", "DELETE"],
                },
            )
        return self._session_instance

    def _headers(self) -> Dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "content-type": "application/json",
            "accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
    ) -> HttpResponse:
        import httpx

        from fluid_build.observability.reporter import CredentialRedirectRefused

        _refuse_dot_segments(path)
        url = f"{self.api_url}{path}"
        self._log.debug("%s %s", method, url)
        try:
            resp = self._session().request(
                method,
                url,
                headers=self._headers(),
                json=json_body,
                timeout=_TIMEOUT,
            )
        except CredentialRedirectRefused as exc:
            # Not retried (the hook runs above the retry transport) and not
            # followed: the key and body are for the configured origin only.
            raise ProviderError(
                f"Refused to follow a redirect from the Entropy Data API: {exc}. "
                "The API key and request body were not sent there; if the API moved, "
                "update DMM_API_URL."
            ) from exc
        except (
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            httpx.ProxyError,
            httpx.ConnectTimeout,  # requests' ConnectTimeout was a ConnectionError first
        ) as exc:
            raise ProviderError(f"Connection failed: {url} — {exc}") from exc
        except httpx.TimeoutException as exc:
            raise ProviderError(f"Request timed out: {url}") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise ProviderError(f"HTTP request failed: {url} — {exc}") from exc

        if resp.status_code >= 400:
            body = self._redact_error_body(resp.text)
            raise ProviderError(
                f"Entropy Data API error {resp.status_code} on {method} {path}: {body}"
            )
        return resp

    def _require_api_key(self) -> None:
        if not self.api_key:
            raise ProviderError(
                "DMM_API_KEY environment variable is required.\n"
                "Generate one at: https://app.entropy-data.com "
                "-> Organization -> Settings -> API Keys"
            )
