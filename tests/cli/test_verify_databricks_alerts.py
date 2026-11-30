# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` on Databricks: the owner breach alert dimension.

An expose that asks for data quality monitoring, in a contract with ``metadata.owner.email``,
has one SQL alert that emails the owner (``iac/providers/databricks_alerts.py``). Verify finds
it by its display name and reports it missing, duplicated, paused, emailing someone else,
unable to evaluate, or in breach; ``skip`` when nothing asks.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.iac.providers.databricks import managed_alerts

from .test_verify_databricks import CONTRACT, StubWorkspace, verify

pytestmark = pytest.mark.unit

OWNER = "curator@library.example.org"
NAME = "fluid dbx.fake.orders: orders data quality"


def _watched() -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    contract["metadata"]["owner"]["email"] = OWNER
    contract["exposes"][0]["qos"] = {"freshnessSLO": "PT1H"}
    return contract


class AlertWorkspace(StubWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self.alerts: List[Dict[str, Any]] = []
        self.alert_page_size = 100
        # A monitored expose's apply also adds nothing GetTable shows, so the other
        # dimensions stay as StubWorkspace serves them.

    def add_alert(
        self,
        *,
        name: str = NAME,
        recipients: Optional[List[str]] = None,
        state: str = "OK",
        paused: bool = False,
        query: Optional[str] = None,
        lifecycle: str = "ACTIVE",
    ) -> None:
        (expected,) = managed_alerts(_watched(), {"DATABRICKS_WAREHOUSE_ID": "wh-1"})
        self.alerts.append(
            {
                "id": f"alert-{len(self.alerts) + 1}",
                "display_name": name,
                "lifecycle_state": lifecycle,
                "query_text": expected.query() if query is None else query,
                "schedule": {"pause_status": "PAUSED" if paused else "UNPAUSED"},
                "evaluation": {
                    "state": state,
                    "last_evaluated_at": "2026-11-30T21:00:00Z",
                    "notification": {
                        "subscriptions": [
                            {"user_email": email} for email in (recipients or [OWNER])
                        ]
                    },
                },
            }
        )

    def answer(self, method: str, path: str, query: Dict[str, Any]) -> Dict[str, Any]:
        if path == "/api/2.0/alerts":
            start = int(query.get("page_token") or 0)
            size = min(int(query.get("page_size") or 100), self.alert_page_size)
            out: Dict[str, Any] = {"alerts": self.alerts[start : start + size]}
            if start + size < len(self.alerts):
                out["next_page_token"] = str(start + size)
            return out
        return super().answer(method, path, query)


@pytest.fixture
def workspace(monkeypatch) -> AlertWorkspace:
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-1")
    return AlertWorkspace()


def _dimension(result: Dict[str, Any]) -> Dict[str, Any]:
    return result["dimensions"]["owner_alerts"]


def test_nothing_asks_so_the_dimension_is_skipped(workspace):
    result = verify(workspace)
    assert _dimension(result)["status"] == "skip"
    assert not any(call[1] == "/api/2.0/alerts" for call in workspace.calls)


def test_the_alert_present_once_emailing_the_owner_passes(workspace):
    workspace.add_alert()
    result = verify(workspace, _watched())

    assert _dimension(result)["status"] == "pass"
    assert result["status"] == "match"


def test_no_alert_is_critical_and_says_to_apply(workspace):
    result = verify(workspace, _watched())

    assert _dimension(result)["status"] == "fail"
    assert result["severity"]["level"] == "CRITICAL"
    (action,) = result["severity"]["actions"]
    assert action.startswith("Run fluid apply")
    # The identity that runs verify sees only the alerts shared with it.
    assert "the identity running fluid verify" in action


def test_a_trashed_alert_does_not_count(workspace):
    workspace.add_alert(lifecycle="DELETED")
    assert _dimension(verify(workspace, _watched()))["status"] == "fail"


def test_two_alerts_of_the_name_are_a_duplicate(workspace):
    workspace.add_alert()
    workspace.add_alert()
    dim = _dimension(verify(workspace, _watched()))
    assert dim["status"] == "fail" and "2 alerts are named" in dim["message"]


def test_the_alert_on_the_second_page_is_found(workspace):
    workspace.alert_page_size = 1
    workspace.add_alert(name="someone else's alert")
    workspace.add_alert()
    assert _dimension(verify(workspace, _watched()))["status"] == "pass"


@pytest.mark.parametrize(
    "kwargs, says",
    [
        ({"paused": True}, "is paused"),
        (
            {"recipients": [OWNER, "desk@library.example.org"]},
            "does not email metadata.owner.email alone",
        ),
        ({"recipients": ["desk@library.example.org"]}, "does not email metadata.owner.email alone"),
    ],
)
def test_an_alert_that_would_not_tell_the_owner_fails(workspace, kwargs, says):
    workspace.add_alert(**kwargs)
    result = verify(workspace, _watched())

    assert _dimension(result)["status"] == "fail"
    assert says in _dimension(result)["message"]
    assert result["severity"]["level"] == "CRITICAL"


def test_an_alert_that_cannot_evaluate_names_the_grant(workspace):
    workspace.add_alert(state="ERROR")
    result = verify(workspace, _watched())

    assert "cannot evaluate its query" in _dimension(result)["message"]
    assert any(
        "SELECT on system.data_quality_monitoring.table_results" in action
        for action in result["severity"]["actions"]
    )


def test_an_alert_in_breach_is_a_warning_not_a_failure(workspace):
    # The alert works: Databricks judged the table unhealthy and the owner was emailed.
    # That is the data's state, not drift, so verify --strict does not fail on it.
    workspace.add_alert(state="TRIGGERED")
    result = verify(workspace, _watched())
    dim = _dimension(result)

    assert dim["status"] == "warn"
    assert any("main.sales.orders is in breach" in w for w in dim["warnings"])
    assert result["status"] == "match"
    assert result["severity"]["level"] != "CRITICAL"


def test_a_changed_query_is_a_warning_not_a_failure(workspace):
    workspace.add_alert(query="SELECT 0 AS unhealthy")
    result = verify(workspace, _watched())
    dim = _dimension(result)

    assert dim["status"] == "warn"
    assert any("runs another query" in w for w in dim["warnings"])
    assert result["status"] == "match"


def test_no_evaluation_yet_is_a_note(workspace):
    workspace.add_alert(state="UNKNOWN")
    dim = _dimension(verify(workspace, _watched()))

    assert dim["status"] == "pass"
    assert dim["warnings"] == [f"alert {NAME!r} has not evaluated yet"]


def test_the_owner_address_is_not_in_the_report(workspace):
    workspace.add_alert(recipients=["desk@library.example.org"])
    result = verify(workspace, _watched())
    assert OWNER not in str(result)


def test_the_console_shows_the_dimension_and_each_finding(workspace, capsys):
    from fluid_build.cli.verify import _render_findings_dimensions

    workspace.add_alert(paused=True)
    _render_findings_dimensions(verify(workspace, _watched())["dimensions"])
    shown = capsys.readouterr().out

    assert "Owner breach alerts" in shown
    assert f"alert {NAME!r} is paused" in shown
    assert "Fix: Run fluid apply, which starts it again" in shown
    assert "admin of the catalog" not in shown


def test_the_console_shows_a_breach_as_a_warning(workspace, capsys):
    from fluid_build.cli.verify import _render_findings_dimensions

    workspace.add_alert(state="TRIGGERED")
    _render_findings_dimensions(verify(workspace, _watched())["dimensions"])
    shown = capsys.readouterr().out

    assert "WARN" in shown and "main.sales.orders is in breach" in shown
