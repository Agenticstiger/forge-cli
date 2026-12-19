# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The requests a catalog publish sends, listed before it sends them.

A registrar's publish and its dry run run the same code. The publish talks to
the catalog through :func:`http_client`; a dry run hands the registrar a
:class:`RequestRecorder` instead, whose client is an ``httpx`` client on a
``MockTransport``: every request the publish code builds is recorded as a
:class:`PlannedRequest` and answered locally, and no socket is opened. So the
plan is, by construction, the requests the publish sends. There is no second
description of them to drift from the first.

Reads in between writes (a GET for what the catalog already holds) are answered
as an empty catalog would answer them, and the plan says so: the requests it
lists are the ones a first publish sends. Against a catalog that already holds
the product, a publish can leave out a write the read shows is not needed (an
existing team), or add one the read asks for (retiring a contract the product
no longer names). A value a request takes from an earlier response (an entity
id) shows as ``<id from step N>``.

The pattern is a recording transport over the real client, as
``httpx.MockTransport`` (BSD-3-Clause) offers it, and the client-side dry run
of ``kubectl --dry-run=client``: each request is built and printed, never sent.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

#: Headers a plan shows as sent; every other header shows as ``<redacted>``.
#: An allow-list, as the Command Center dry run does, so a new credential
#: header is masked without anyone listing it.
SHOWN_HEADERS = frozenset({"content-type", "accept"})

REDACTED = "<redacted>"

#: How a value taken from an earlier response is spelled in a plan.
_FROM_STEP = re.compile(r"<[a-zA-Z ]+ from step (\d+)>")

Answer = Callable[["PlannedRequest", int], Tuple[int, Any]]


class PlanRefused(Exception):
    """The publish would refuse before sending anything; the message says why."""


@dataclass(frozen=True)
class PlannedRequest:
    """One request a publish sends.

    ``headers`` are already masked. ``body`` is the decoded JSON body, or the
    text of a non-JSON body (a YAML document), or ``None``. ``kind`` is
    ``read`` for a GET and ``write`` for everything else.
    """

    step: int
    method: str
    path: str
    params: Tuple[Tuple[str, str], ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)
    body: Any = None

    @property
    def kind(self) -> str:
        return "read" if self.method == "GET" else "write"

    @property
    def takes_from_steps(self) -> Tuple[int, ...]:
        """The steps whose responses this request takes a value from."""
        text = json.dumps([self.path, list(self.params), self.body], sort_keys=True, default=str)
        return tuple(sorted({int(n) for n in _FROM_STEP.findall(text)}))

    def to_dict(self) -> Dict[str, Any]:
        """A request as a dry run prints it: secrets in the body and the query masked
        by the shared redactor, as every printed report is."""
        from fluid_build.observability.secret_redactor import (
            is_sensitive_key_name,
            redact_value,
        )

        out: Dict[str, Any] = {
            "step": self.step,
            "kind": self.kind,
            "method": self.method,
            "path": self.path,
        }
        if self.params:
            grouped: Dict[str, List[str]] = {}
            for name, value in self.params:
                grouped.setdefault(name, []).append(
                    REDACTED if is_sensitive_key_name(name) else value
                )
            out["params"] = {
                name: (values[0] if len(values) == 1 else values)
                for name, values in grouped.items()
            }
        out["headers"] = dict(self.headers)
        if self.body is not None:
            out["body"] = redact_value(self.body, short_values=False)
        taken = self.takes_from_steps
        if taken:
            out["takes_from_steps"] = list(taken)
        return out


def mask_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """``headers`` with every value outside :data:`SHOWN_HEADERS` shown as ``<redacted>``."""
    return {
        name: (value if name.lower() in SHOWN_HEADERS else REDACTED)
        for name, value in headers.items()
        if name.lower() not in _TRANSPORT_HEADERS
    }


# Headers httpx adds on its own; they say nothing about what the publish sends.
_TRANSPORT_HEADERS = frozenset(
    {"host", "accept-encoding", "connection", "user-agent", "content-length"}
)


def _decoded_body(content: bytes, content_type: str) -> Any:
    if not content:
        return None
    text = content.decode("utf-8", errors="replace")
    if "json" in content_type.lower():
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


def from_step(step: int, what: str = "id") -> str:
    """How a plan spells a value a request takes from step ``step``'s response."""
    return f"<{what} from step {step}>"


class RequestRecorder:
    """Records each request a registrar builds and answers it without a network.

    ``answer(request, step)`` gives the ``(status, json body)`` an empty catalog
    would answer with; ``None`` as the body sends no body.
    """

    def __init__(self, answer: Answer) -> None:
        self._answer = answer
        self.requests: List[PlannedRequest] = []

    def _handle(self, request: Any) -> Any:
        import httpx

        step = len(self.requests) + 1
        planned = PlannedRequest(
            step=step,
            method=request.method,
            # The path as it goes on the wire (an id with a reserved character is quoted).
            path=request.url.raw_path.split(b"?", 1)[0].decode("ascii"),
            params=tuple((str(k), str(v)) for k, v in request.url.params.multi_items()),
            headers=mask_headers(
                {k.decode("latin-1"): v.decode("latin-1") for k, v in request.headers.raw}
            ),
            body=_decoded_body(request.content, request.headers.get("content-type", "")),
        )
        self.requests.append(planned)
        status, body = self._answer(planned, step)
        if body is None:
            return httpx.Response(status)
        return httpx.Response(status, json=body)

    def client(self, *, base_url: str, timeout: float) -> Any:
        """An ``httpx.Client`` that records instead of sending. No event hooks run, so
        no host name is resolved either."""
        import httpx

        from fluid_build.util.safe_http import UnsafeURLError, check_url_shape

        if base_url:
            # What the real client refuses before any lookup, so a dry run refuses it too.
            try:
                check_url_shape(base_url)
            except UnsafeURLError as exc:
                raise PlanRefused(str(exc)) from exc
        return httpx.Client(
            base_url=(base_url or "").rstrip("/"),
            timeout=timeout,
            transport=httpx.MockTransport(self._handle),
        )


def empty_catalog_answer(request: PlannedRequest, step: int) -> Tuple[int, Any]:
    """What a catalog holding nothing answers: a GET finds nothing, a write is accepted."""
    if request.method == "GET":
        return 404, None
    return 200, {}


def http_client(recorder: Optional[RequestRecorder], *, base_url: str, timeout: float) -> Any:
    """The client a registrar sends through: the recorder's on a dry run, else the
    SSRF-guarded one every outbound call uses."""
    if recorder is not None:
        return recorder.client(base_url=base_url, timeout=timeout)
    from fluid_build.util.safe_http import safe_httpx_client

    return safe_httpx_client(base_url=base_url, timeout=timeout, allow_private=True)


#: What a dry run says its empty-catalog reads leave out.
ASSUMES = (
    "Reads are answered as an empty catalog answers them, so the requests are those of a "
    "first publish. Against a catalog that already holds the product, a write a read shows "
    "is not needed is left out, and stale entries the product no longer names are retired "
    "or cancelled."
)


def describe_plan(
    *,
    target: str,
    endpoint: str,
    requests: List[PlannedRequest],
    notes: List[str],
    lineage: Dict[str, Any],
) -> Dict[str, Any]:
    """A dry run's report of ``requests``, in the Command Center dry run's shape
    (``endpoint``, ``headers``, ``lineage``, ``summary``) plus ``requests``, ``assumes``
    and ``notes``."""
    shown = [request.to_dict() for request in requests]
    writes = sum(1 for request in shown if request["kind"] == "write")
    # Only a header every request sends, with the same value: a request that differs
    # (the YAML contract import) shows its own in its entry.
    headers: Dict[str, str] = dict(shown[0]["headers"]) if shown else {}
    for request in shown[1:]:
        headers = {n: v for n, v in headers.items() if request["headers"].get(n) == v}
    return {
        "endpoint": endpoint,
        "headers": headers,
        "requests": shown,
        "assumes": ASSUMES,
        "notes": notes,
        "lineage": lineage,
        "summary": (
            f"dry run: {writes} write(s) and {len(shown) - writes} read(s) to {target}, reads "
            f"answered as an empty catalog answers them; "
            f"{len(lineage.get('edges') or [])} upstream lineage edge(s); "
            f"--format json lists each request"
        ),
    }


def preview_publish(registrar: Any, name: str, contract: Mapping[str, Any]) -> Dict[str, Any]:
    """The dry-run report of publishing ``contract`` with ``registrar``: its plan, as
    :func:`describe_plan` shapes it. A registrar that cannot plan (one outside this package)
    is described as such, with no requests. Raises :class:`PlanRefused` when the publish
    would refuse before sending anything."""
    from fluid_build.api.catalog_publication import CatalogPublicationPayload
    from fluid_build.observability.secret_redactor import redact_secret_text
    from fluid_build.providers.catalogs.fluid_cc.provider import derived_lineage_edges

    # One edge per consume, as the Command Center dry run derives them.
    edges, declared_in = derived_lineage_edges(dict(contract))
    lineage = {"declared_in": declared_in, "edges": edges}
    # Only a registrar that plans through this module's recorder: a ``plan`` of any other
    # kind is not known to send nothing.
    if not isinstance(registrar, PlannedPublish):
        return {
            "requests": [],
            "lineage": lineage,
            "summary": f"dry run: {name} cannot list the requests it sends",
        }
    return describe_plan(
        target=name,
        # The same masking every printed report gets (a password in the URL's userinfo, a
        # token in its query).
        endpoint=redact_secret_text(str(registrar._plan_base_url()), short_values=False),
        requests=registrar.plan(CatalogPublicationPayload.from_contract(contract, {})),
        notes=list(registrar.plan_notes()),
        lineage=lineage,
    )


class PlannedPublish:
    """What a registrar dataclass gets for a dry run that is its publish.

    The registrar keeps one field, ``_recorder`` (``None`` on a publish), sends every
    request through :meth:`_http_client`, and may answer reads its own way in
    :meth:`_plan_answer`. :meth:`plan` runs ``register_payload`` on a copy whose
    recorder is set, so it is the publish code that builds every planned request.
    """

    _recorder: Optional[RequestRecorder]
    timeout_seconds: int

    def _plan_base_url(self) -> str:
        """The endpoint the registrar sends to."""
        raise NotImplementedError

    def _http_client(self) -> Any:
        return http_client(
            self._recorder, base_url=self._plan_base_url(), timeout=float(self.timeout_seconds)
        )

    def _plan_answer(self, request: PlannedRequest, step: int) -> Tuple[int, Any]:
        return empty_catalog_answer(request, step)

    def _planning_copy(self, recorder: RequestRecorder) -> Any:
        import dataclasses

        return dataclasses.replace(self, _recorder=recorder)  # type: ignore[type-var]

    def plan_notes(self) -> List[str]:
        """What a reader of the plan should know that the requests do not show."""
        return []

    def plan(self, payload: Any) -> List[PlannedRequest]:
        """The requests ``register_payload(payload)`` sends, in order, with no network.

        Raises :class:`PlanRefused` when the publish would refuse, with its reason.
        """
        recorder = RequestRecorder(self._plan_answer)
        result = self._planning_copy(recorder).register_payload(payload)
        if not result.succeeded:
            raise PlanRefused(result.error or "the publish would fail before it finished")
        return list(recorder.requests)


__all__ = [
    "ASSUMES",
    "PlanRefused",
    "PlannedPublish",
    "PlannedRequest",
    "REDACTED",
    "RequestRecorder",
    "SHOWN_HEADERS",
    "describe_plan",
    "empty_catalog_answer",
    "from_step",
    "http_client",
    "mask_headers",
    "preview_publish",
]
