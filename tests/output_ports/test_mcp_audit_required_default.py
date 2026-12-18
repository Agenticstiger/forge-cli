# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``agentPolicy.auditRequired`` defaults to true when the block leaves it out.

Every bundled schema declares ``auditRequired`` with ``"default": true``. The gateway read an
omitted key as false, so an expose whose ``agentPolicy`` block named other keys (and not this
one) was served when the audit record could not be written. An expose with no ``agentPolicy``
block at all has nothing to default and is unchanged. The start-up notice reads the key the
same way the gateway does. What the gateway does with it is tested beside the other audit
write failures, in ``test_mcp_audit_write_failure.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import pytest

pytest.importorskip("mcp")

from fluid_build.cli.mcp_output_port import _audit_notice  # noqa: E402
from fluid_build.output_ports.mcp.policy import audit_required  # noqa: E402


@pytest.fixture(autouse=True)
def _own_working_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)


def _expose_with(agent_policy: Any) -> Dict[str, Any]:
    policy = {} if agent_policy is _ABSENT else {"policy": {"agentPolicy": agent_policy}}
    return {"exposeId": "customer_profiles", **policy}


_ABSENT = object()


@pytest.mark.parametrize(
    ("agent_policy", "required"),
    [
        (_ABSENT, False),
        (None, False),
        ({}, True),
        ({"canStore": False}, True),
        ({"auditRequired": None}, True),
        ({"auditRequired": True}, True),
        ({"auditRequired": False}, False),
        ({"auditRequired": False, "canStore": False}, False),
        ({"auditRequired": "false"}, True),
        ({"auditRequired": 0}, True),
        ([], True),
        ("", True),
        (0, True),
        (False, True),
        ("x", True),
        ([1], True),
    ],
)
def test_the_reading_of_auditRequired(agent_policy: Any, required: bool) -> None:
    assert audit_required(_expose_with(agent_policy)) is required


def test_an_expose_with_no_policy_block_does_not_require_the_audit() -> None:
    assert audit_required({"exposeId": "x"}) is False
    assert audit_required({"exposeId": "x", "policy": None}) is False
    assert audit_required({"exposeId": "x", "policy": {}}) is False


@pytest.mark.parametrize(
    ("agent_policy", "notice"),
    [
        (_ABSENT, False),
        ({"auditRequired": False}, False),
        ({"auditRequired": True}, True),
        ({"canStore": False}, True),
        ({}, True),
    ],
)
def test_the_start_up_notice_fires_for_the_exposes_the_gate_covers(
    monkeypatch: pytest.MonkeyPatch, agent_policy: Any, notice: bool
) -> None:
    monkeypatch.delenv("FLUID_AUDIT_ROOT", raising=False)
    expose = _expose_with(agent_policy)

    text: Optional[str] = _audit_notice(expose)

    assert (text is not None) is notice
    assert (text is not None) is audit_required(expose)
    if text is not None:
        assert "FLUID_AUDIT_ROOT" in text


def test_the_start_up_notice_is_quiet_when_an_audit_root_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(tmp_path / "audit"))

    assert _audit_notice(_expose_with({"canStore": False})) is None
