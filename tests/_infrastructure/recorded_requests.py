# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Record the requests a catalog push sends, and compare them with its dry-run plan.

:func:`record_push` hooks the SSRF-guarded client every registrar sends through, so
each request is recorded as it leaves, in the same :class:`PlannedRequest` form a
dry run plans it in. :func:`assert_same_requests` then holds plan and push equal.
"""

from __future__ import annotations

import json
from typing import Any, List


def record_push(monkeypatch: Any) -> List[Any]:
    """The list every request a push sends from now on is appended to."""
    from fluid_build.build_runners.catalog_registrars._request_plan import (
        PlannedRequest,
        mask_headers,
    )
    from fluid_build.util import safe_http

    sent: List[Any] = []
    real = safe_http.safe_httpx_client

    def record(request: Any) -> None:
        request.read()
        content_type = request.headers.get("content-type", "")
        body: Any = None
        if request.content:
            text = request.content.decode("utf-8")
            body = json.loads(text) if "json" in content_type else text
        sent.append(
            PlannedRequest(
                step=len(sent) + 1,
                method=request.method,
                path=request.url.path,
                params=tuple((k, v) for k, v in request.url.params.multi_items()),
                headers=mask_headers(
                    {k.decode("latin-1"): v.decode("latin-1") for k, v in request.headers.raw}
                ),
                body=body,
            )
        )

    def recording_client(*args: Any, **kwargs: Any) -> Any:
        hooks = dict(kwargs.pop("event_hooks", None) or {})
        hooks["request"] = [*hooks.get("request", []), record]
        return real(*args, event_hooks=hooks, **kwargs)

    monkeypatch.setattr(safe_http, "safe_httpx_client", recording_client)
    return sent


def assert_same_requests(planned: List[Any], sent: List[Any]) -> None:
    """Request for request, equal. A ``<... from step N>`` value in the plan matches
    whatever the catalog answered at that step."""
    assert [(r.method, r.path) for r in planned] == [(r.method, r.path) for r in sent]
    for plan, push in zip(planned, sent, strict=True):
        plan_params, push_params = dict(plan.params), dict(push.params)
        assert plan_params.keys() == push_params.keys(), (plan.path, plan_params, push_params)
        for name, value in plan_params.items():
            if " from step " not in value:
                assert value == push_params[name], (plan.path, name)
        assert plan.body == push.body, plan.path
        assert dict(plan.headers) == dict(push.headers), plan.path
