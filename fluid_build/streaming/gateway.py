# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A client of the Flink SQL Gateway's REST API: one session, one statement per request.

The protocol is the gateway's own (Flink docs, "SQL Gateway REST Endpoint"): open a session,
POST each statement, poll its operation until it finishes, page its result, close the
session. The one thing forge needs beyond that is the job id an INSERT returns.

Every request goes through ``safe_httpx_client`` (DNS-pinned, no redirects) with a request
hook that refuses a link-local or cloud-metadata address even when the operator listed the
host, and the operator's gateway allowlist is asked before the first request. A response
body is never echoed: the gateway may quote the statement, and the statement names the
catalog. Errors say what failed and where, not what the server said.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from fluid_build._errors import doc_url
from fluid_build.streaming.policy import FlinkPolicyError, refuse_unless_gateway_allowed
from fluid_build.streaming.runtime import StreamingError

#: The REST versions this client speaks, newest first. The gateway offers its own list.
_VERSIONS = ("v3", "v2", "v1")
_TERMINAL = {"FINISHED", "ERROR", "CANCELED", "CLOSED", "TIMEOUT"}
_HANDLE = re.compile(r"^[0-9a-fA-F-]{8,64}\Z")
_JOB_ID = re.compile(r"^[0-9a-f]{32}\Z")
#: Pages of one result: a statement of this lane returns a few rows.
_MAX_PAGES = 200


class GatewayError(StreamingError):
    """The gateway could not do what was asked; the message never carries its response."""


@dataclass(frozen=True)
class Result:
    """What a statement returned: its column names, rows of plain values, and the job id."""

    columns: tuple[str, ...] = ()
    rows: tuple[tuple[Any, ...], ...] = ()
    job_id: Optional[str] = None


@dataclass
class GatewayClient:
    """One gateway, with its policy decided and its client built, no request made yet."""

    url: str
    token_env: Optional[str] = None
    environ: Optional[Mapping[str, str]] = field(default=None, repr=False)  # may hold the token
    timeout: float = 30.0
    #: How long a statement may take to finish. A submit is quick; a DDL on a busy catalog is not.
    statement_deadline: float = 120.0
    _client: Any = field(default=None, init=False, repr=False)
    _version: str = field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        self.url = self.url.rstrip("/")
        # Before a client is built, a variable read or a request made.
        refuse_unless_gateway_allowed(self.url, token_env=self.token_env, environ=self.environ)
        self._client = self._build()

    def _build(self) -> Any:
        from fluid_build.build_runners._deployment_host_policy import (
            DeploymentHostError,
            request_guard,
        )
        from fluid_build.util.safe_http import safe_httpx_client

        link_local = request_guard(self.url, engine="flink-session", operator_supplied=True)

        def guard(request: Any) -> None:
            # Worded for a gateway the contract named, not one given on a command line.
            try:
                link_local(request)
            except DeploymentHostError as exc:
                raise FlinkPolicyError(
                    what="the managed Flink session target would send SQL to a refused address",
                    why=exc.why,
                    fix=(
                        "Name the gateway of the cluster that runs this job in "
                        "parameters.flink.session.gateway. A host whose name resolves to a "
                        "link-local or cloud metadata address cannot be listed."
                    ),
                    doc=doc_url(),
                ) from None

        headers: dict[str, str] = {}
        if self.token_env:
            env = os.environ if self.environ is None else self.environ
            token = env.get(self.token_env, "")
            if not token:
                raise GatewayError(
                    f"The variable {self.token_env} holds the gateway token and is not set"
                )
            headers["Authorization"] = f"Bearer {token}"
        return safe_httpx_client(
            self.url,
            allow_private=True,
            require_https=bool(self.token_env),
            timeout=self.timeout,
            headers=headers,
            # The allowlist was asked above, by name; this hook is the link-local and
            # metadata refusal, on the address the connection is pinned to.
            event_hooks={"request": [guard]},
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def __enter__(self) -> "GatewayClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- requests -----------------------------------------------------------------

    def _call(self, method: str, path: str, *, body: Any = None, params: Any = None) -> Any:
        import httpx

        try:
            response = self._client.request(method, path, json=body, params=params)
        except httpx.HTTPError as exc:
            raise GatewayError(
                f"The Flink gateway did not answer {method} {path} ({type(exc).__name__})"
            ) from None
        if response.status_code >= 400:
            raise GatewayError(
                f"The Flink gateway answered {method} {path} with HTTP {response.status_code}"
            )
        try:
            return response.json()
        except ValueError:
            raise GatewayError(
                f"The Flink gateway's answer to {method} {path} is not JSON"
            ) from None

    def negotiate(self) -> str:
        """The newest REST version both sides speak; the gateway lists what it offers."""
        if self._version:
            return self._version
        offered = self._call("GET", "/api_versions").get("versions")
        offered = {str(v).lower() for v in offered} if isinstance(offered, list) else set()
        for version in _VERSIONS:
            if version in offered:
                self._version = version
                return version
        raise GatewayError(
            f"The Flink gateway offers REST versions {sorted(offered)}; this client speaks "
            f"{sorted(_VERSIONS)}"
        )

    def flink_version(self) -> tuple[int, int]:
        """The cluster's Flink ``(major, minor)``, from ``GET /info``."""
        info = self._call("GET", f"/{self.negotiate()}/info")
        match = re.match(r"^(\d+)\.(\d+)", str(info.get("version", "")))
        if not match:
            raise GatewayError("The Flink gateway did not report a Flink version")
        return int(match.group(1)), int(match.group(2))

    def open_session(self, name: str) -> str:
        body = {"sessionName": name, "properties": {}}
        handle = self._call("POST", f"/{self.negotiate()}/sessions", body=body).get("sessionHandle")
        if not isinstance(handle, str) or not _HANDLE.match(handle):
            raise GatewayError("The Flink gateway returned no usable session handle")
        return handle

    def close_session(self, handle: str) -> None:
        """Best effort: a session the gateway already dropped is not an error here."""
        try:
            self._call("DELETE", f"/{self.negotiate()}/sessions/{handle}")
        except GatewayError:
            pass

    def execute(self, handle: str, statement: str, *, deadline: Optional[float] = None) -> Result:
        """Run one statement in the session and return what it produced.

        ``deadline`` is how long this statement may take, in seconds; the client's
        ``statement_deadline`` when not given.
        """
        limit = self.statement_deadline if deadline is None else deadline
        base = f"/{self.negotiate()}/sessions/{handle}"
        operation = self._call("POST", f"{base}/statements", body={"statement": statement}).get(
            "operationHandle"
        )
        if not isinstance(operation, str) or not _HANDLE.match(operation):
            raise GatewayError("The Flink gateway returned no usable operation handle")
        deadline = time.monotonic() + limit
        while True:
            status = self._call("GET", f"{base}/operations/{operation}/status").get("status")
            if status in _TERMINAL:
                break
            if time.monotonic() >= deadline:
                raise GatewayError("A statement did not finish before the deadline")
            time.sleep(0.2)
        if status != "FINISHED":
            # The reason is the server's text, which may quote the statement: not repeated.
            raise GatewayError(f"A statement ended {status}; read the gateway's log for why")
        return self._result(base, operation, limit)

    def _result(self, base: str, operation: str, limit: float) -> Result:
        columns: tuple[str, ...] = ()
        rows: list[tuple[Any, ...]] = []
        job_id: Optional[str] = None
        token = 0
        deadline = time.monotonic() + limit
        pages = empty = 0
        while pages < _MAX_PAGES:
            page = self._call(
                "GET",
                f"{base}/operations/{operation}/result/{token}",
                params={"rowFormat": "JSON"},
            )
            kind = page.get("resultType")
            if isinstance(page.get("jobID"), str):
                job_id = page["jobID"]
            payload = page.get("results") or {}
            if not columns and payload.get("columns"):
                columns = tuple(str(c.get("name")) for c in payload["columns"])
            data = payload.get("data") or []
            for row in data:
                rows.append(tuple(row.get("fields") or ()))
            if kind == "EOS":
                break
            if kind == "NOT_READY" or (kind == "PAYLOAD" and not data):
                # A query that is still running answers with pages that hold no rows (a batch
                # SELECT over a table does for as long as its job takes): wait for it, up to the
                # deadline, instead of counting the pages. A page with rows is what _MAX_PAGES
                # bounds.
                if time.monotonic() >= deadline:
                    raise GatewayError("A statement's result was not ready before the deadline")
                empty += 1
                if kind == "NOT_READY" or empty > 3:  # a result that is empty for good ends at once
                    time.sleep(0.2)
                if kind == "PAYLOAD":
                    token += 1
                continue
            pages += 1
            token += 1
        else:
            raise GatewayError("A statement's result had more pages than this client reads")
        if job_id is None and columns and columns[0].lower().replace("_", " ") == "job id" and rows:
            job_id = str(rows[0][0])
        if job_id is not None and not _JOB_ID.match(job_id):
            raise GatewayError("The Flink gateway returned a job id that is not 32 hex digits")
        return Result(columns, tuple(rows), job_id)

    def rows(self, handle: str, statement: str) -> list[dict[str, Any]]:
        """The rows of a statement as dicts keyed by column name (``SHOW JOBS``)."""
        result = self.execute(handle, statement)
        return [dict(zip(result.columns, row, strict=False)) for row in result.rows]
