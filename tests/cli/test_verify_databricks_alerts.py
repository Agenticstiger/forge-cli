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
NAME = "fluid main.sales.orders data quality"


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
    ) -> Dict[str, Any]:
        """The alert an apply of ``_watched()`` creates, as the workspace lists it, with the
        parts given changed."""
        (expected,) = managed_alerts(_watched(), {"DATABRICKS_WAREHOUSE_ID": "wh-1"})
        alert = copy.deepcopy(expected.body("wh-1"))
        alert.update(
            id=f"alert-{len(self.alerts) + 1}", display_name=name, lifecycle_state=lifecycle
        )
        if query is not None:
            alert["query_text"] = query
        alert["schedule"]["pause_status"] = "PAUSED" if paused else "UNPAUSED"
        alert["evaluation"].update(state=state, last_evaluated_at="2026-11-30T21:00:00Z")
        alert["evaluation"]["notification"]["subscriptions"] = [
            {"user_email": email} for email in (recipients or [OWNER])
        ]
        self.alerts.append(alert)
        return alert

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


def _put(alert: Dict[str, Any], path: str, value: Any) -> None:
    """Set ``path`` (dotted) of ``alert``, or take it out when ``value`` is ``None``."""
    *parents, last = path.split(".")
    for key in parents:
        alert = alert[key]
    if value is None:
        alert.pop(last)
    else:
        alert[last] = value


@pytest.mark.parametrize(
    "path, value, part",
    [
        ("query_text", "SELECT 0 AS unhealthy", "query"),
        ("query_text", "", "query"),
        ("evaluation.threshold", {"value": {"double_value": 1000000}}, "threshold"),
        ("evaluation.threshold", {"column": {"name": "unhealthy"}}, "threshold"),
        ("evaluation.threshold", {"value": {"string_value": "0"}}, "threshold"),
        ("evaluation.threshold", {"value": {"double_value": "many"}}, "threshold"),
        ("evaluation.comparison_operator", "LESS_THAN", "comparison"),
        ("evaluation.source.name", "healthy", "source column"),
        ("evaluation.source.aggregation", "STDDEV", "aggregation"),
        ("schedule.quartz_cron_schedule", "0 0 0 1 1 ? 2099", "schedule"),
    ],
)
def test_an_alert_that_checks_something_else_is_not_the_owners(workspace, path, value, part):
    _put(workspace.add_alert(), path, value)
    result = verify(workspace, _watched())
    dim = _dimension(result)

    assert dim["status"] == "fail"
    assert f"its {part} is not what fluid apply sets" in dim["message"]
    if value and value != "healthy":  # a word of the messages too
        assert str(value) not in str(result)  # another person's text is not repeated
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"
    assert any(action.startswith("Run fluid apply") for action in result["severity"]["actions"])


@pytest.mark.parametrize("threshold", [None, {}, {"value": None}, {"value": {}}])
def test_a_threshold_without_a_value_is_one_not_served(workspace, threshold):
    workspace.add_alert()["evaluation"]["threshold"] = threshold
    dim = _dimension(verify(workspace, _watched()))

    assert dim["status"] == "warn"
    assert any("without its threshold" in w for w in dim["warnings"])


def test_a_breach_of_another_alert_is_not_told_as_the_tables(workspace):
    workspace.add_alert(state="TRIGGERED", query="SELECT 1 AS unhealthy")
    dim = _dimension(verify(workspace, _watched()))

    assert dim["status"] == "fail"
    assert not any("is in breach" in w for w in dim["warnings"])


def test_each_part_that_differs_is_named_once(workspace):
    alert = workspace.add_alert(query="SELECT 0 AS unhealthy")
    _put(alert, "evaluation.comparison_operator", "LESS_THAN")
    (finding,) = _dimension(verify(workspace, _watched()))["findings"]

    assert "its query, comparison is not what fluid apply sets" in finding["message"]


@pytest.mark.parametrize(
    "path, part",
    [
        ("query_text", "query"),
        ("evaluation.threshold", "threshold"),
        ("evaluation.comparison_operator", "comparison"),
        ("evaluation.source", "source column"),
        ("schedule.quartz_cron_schedule", "schedule"),
    ],
)
def test_a_part_the_workspace_does_not_serve_is_a_warning(workspace, path, part):
    _put(workspace.add_alert(), path, None)
    result = verify(workspace, _watched())
    dim = _dimension(result)

    assert dim["status"] == "warn" and dim["findings"] == []
    assert any(f"without its {part}" in w for w in dim["warnings"])
    assert result["status"] == "match"


@pytest.mark.parametrize(
    "path, value",
    [
        ("evaluation.threshold", {"value": {"double_value": 0.0}}),
        ("evaluation.threshold", {"value": {"double_value": "0"}}),
        ("evaluation.source.display", "unhealthy"),
        ("evaluation.notification.retrigger_seconds", "86400"),
        ("effective_run_as", {"user_name": "svc"}),
    ],
)
def test_how_the_workspace_spells_the_same_alert_is_no_difference(workspace, path, value):
    _put(workspace.add_alert(), path, value)
    dim = _dimension(verify(workspace, _watched()))

    assert dim["status"] == "pass" and dim["warnings"] == []


@pytest.mark.parametrize("space", [" ", "\r\n", "\n\n  "], ids=["one line", "crlf", "indented"])
def test_a_query_laid_out_anew_is_the_same_query(workspace, space):
    alert = workspace.add_alert()
    alert["query_text"] = space.join(alert["query_text"].split()) + "\n"

    assert _dimension(verify(workspace, _watched()))["status"] == "pass"


def test_a_query_that_differs_in_one_word_is_another_query(workspace):
    alert = workspace.add_alert()
    alert["query_text"] = alert["query_text"].replace("latest = 1", "latest = 2")

    assert _dimension(verify(workspace, _watched()))["status"] == "fail"


def test_another_warehouse_is_a_warning(workspace, monkeypatch):
    workspace.add_alert()
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-2")
    dim = _dimension(verify(workspace, _watched()))

    assert dim["status"] == "warn"
    assert any("another SQL warehouse" in w for w in dim["warnings"])
    assert "wh-1" not in str(dim)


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
