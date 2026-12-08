# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Owner breach alerts on Databricks, Stage 1 unit: the alert per monitored expose, who it
emails, the onBreach entries it maps or refuses, the owner default on a job's failures, the
apply notice, the plan action and the ungated removal.

Pure functions only: no ``tofu``, no network. ``test_iac_databricks_alerts_fake_e2e.py`` pins
what real ``tofu`` and the provider do with the module against the stand-in workspace.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import IAC_PLUGINS, build_module
from fluid_build.iac.providers import databricks as dbx
from fluid_build.iac.providers import databricks_alerts as alerts

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

ALERT = "databricks_alert_v2"
OWNER = "curator@library.example.org"
WAREHOUSE = "wh-0123456789abcdef"
KEY = "library_loans_main_circulation_loans"


@pytest.fixture(autouse=True)
def _warehouse(monkeypatch):
    monkeypatch.setenv(dbx.WAREHOUSE_ENV, WAREHOUSE)


def _expose(table: str = "loans", **fields: Any) -> Dict[str, Any]:
    return {
        "exposeId": table,
        "kind": "table",
        "binding": {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"database": "main", "schema": "circulation", "table": table},
        },
        "contract": {"schema": [{"name": "id", "type": "bigint"}]},
        **fields,
    }


def _contract(*exposes: Dict[str, Any], owner: Optional[Any] = OWNER) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": list(exposes) or [_expose(qos={"freshnessSLO": "PT1H"})],
    }
    if owner is not None:
        contract["metadata"]["owner"]["email"] = owner
    return contract


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(IAC_PLUGINS["databricks"], contract))


def _compiled(contract: Dict[str, Any]) -> Any:
    return dbx._compile(contract, {dbx.WAREHOUSE_ENV: WAREHOUSE})


def _kinds(contract: Dict[str, Any]) -> List[str]:
    return [refusal.kind for refusal in _compiled(contract).refusals]


class TestTheAlert:
    def test_an_owner_and_an_slo_give_one_alert_that_emails_the_owner(self):
        (body,) = _module(_contract())["resource"][ALERT].values()

        assert body["display_name"] == "fluid main.circulation.loans data quality"
        assert body["warehouse_id"] == WAREHOUSE
        assert body["evaluation"] == {
            "source": {"name": "unhealthy"},
            "comparison_operator": "GREATER_THAN",
            "threshold": {"value": {"double_value": 0}},
            "empty_result_state": "ERROR",
            "notification": {
                "subscriptions": [{"user_email": OWNER}],
                "notify_on_ok": True,
                "retrigger_seconds": 86400,
            },
        }
        assert body["schedule"] == {
            "quartz_cron_schedule": "0 0 * * * ?",
            "timezone_id": "UTC",
            "pause_status": "UNPAUSED",
        }
        assert "run_as" not in body and "parent_path" not in body

    def test_the_query_reads_the_tables_latest_verdict_and_no_sample_values(self):
        (body,) = _module(_contract())["resource"][ALERT].values()
        query = body["query_text"]

        assert "FROM system.data_quality_monitoring.table_results" in query
        assert "PARTITION BY table_id ORDER BY event_time DESC" in query
        assert (
            "catalog_name = 'main' AND schema_name = 'circulation' AND table_name = 'loans'"
            in query
        )
        assert "SELECT freshness.status AS verdict" in query
        assert "latest = 1 AND verdict = 'Unhealthy'" in query
        for column in ("last_value", "predicted_value", "row_count", "*"):
            assert f"SELECT {column}" not in query

    @pytest.mark.parametrize(
        "fields, verdict",
        [
            ({"qos": {"freshnessSLO": "PT1H"}}, "freshness.status"),
            ({"qos": {"completenessTarget": 0.98}}, "completeness.status"),
            ({"qos": {"freshnessSLO": "PT1H", "completenessTarget": 0.98}}, "status"),
            (
                {
                    "contract": {
                        "schema": [{"name": "id", "type": "bigint"}],
                        "dq": {"rules": [{"id": "a", "type": "anomaly_detection"}]},
                    }
                },
                "status",
            ),
        ],
    )
    def test_it_watches_what_the_expose_asked_for(self, fields, verdict):
        (body,) = _module(_contract(_expose(**fields)))["resource"][ALERT].values()
        assert f"SELECT {verdict} AS verdict" in body["query_text"]

    def test_no_owner_email_gives_no_alert_and_a_warning(self):
        compiled = _compiled(_contract(owner=None))

        assert ALERT not in compiled.resources
        (warning,) = [w for w in compiled.warnings if "no one is emailed" in w]
        # Databricks emails a recipient only when it is a user of the workspace.
        assert "a user of this workspace" in warning

    def test_monitoring_turned_off_gives_no_alert(self):
        expose = _expose(
            qos={"freshnessSLO": "PT1H"},
            contract={
                "schema": [{"name": "id", "type": "bigint"}],
                "dq": {"monitoring": {"enabled": False}},
            },
        )
        assert ALERT not in _compiled(_contract(expose)).resources

    def test_an_expose_without_an_slo_gives_no_alert(self):
        assert ALERT not in _compiled(_contract(_expose())).resources

    def test_each_monitored_expose_gets_its_own(self):
        module = _module(
            _contract(
                _expose(qos={"freshnessSLO": "PT1H"}),
                _expose("holds", qos={"completenessTarget": 0.9}),
            )
        )
        names = sorted(body["display_name"] for body in module["resource"][ALERT].values())
        assert names == [
            "fluid main.circulation.holds data quality",
            "fluid main.circulation.loans data quality",
        ]


class TestOnBreach:
    def test_an_email_to_the_owner_is_mapped_with_its_severity(self):
        expose = _expose(
            qos={"freshnessSLO": "PT1H"},
            observability={
                "onBreach": [{"type": "email", "target": OWNER.upper(), "severity": "critical"}]
            },
        )
        compiled = _compiled(_contract(expose))

        assert not compiled.refusals
        (body,) = compiled.resources[ALERT].values()
        assert body["custom_summary"].startswith("[critical] library.loans loans:")
        assert body["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]

    @pytest.mark.parametrize(
        "entry, says",
        [
            ({"type": "slack", "channel": "#circulation", "severity": "warning"}, "a slack alert"),
            ({"type": "pagerduty", "target": "circulation-oncall"}, "a pagerduty alert"),
            ({"type": "webhook", "url": "https://hooks.library.example.org/x"}, "a webhook alert"),
            ({"type": "custom"}, "a custom alert"),
            (
                {"type": "email", "target": "someone-else@library.example.org"},
                "not metadata.owner.email",
            ),
        ],
    )
    def test_any_other_entry_is_refused_by_its_index(self, entry, says):
        expose = _expose(
            qos={"freshnessSLO": "PT1H"},
            observability={"onBreach": [{"type": "email", "target": OWNER}, entry]},
        )
        (refusal,) = _compiled(_contract(expose)).refusals

        assert refusal.kind == "databricks-alert-recipient"
        assert "exposes[0] (loans) observability.onBreach[1]" in str(refusal)
        assert says in str(refusal)

    def test_an_owner_email_entry_on_an_unwatched_expose_is_refused(self):
        expose = _expose(observability={"onBreach": [{"type": "email", "target": OWNER}]})
        assert _kinds(_contract(expose)) == ["databricks-alert-recipient"]

    def test_an_owner_email_entry_without_an_owner_is_refused(self):
        expose = _expose(
            qos={"freshnessSLO": "PT1H"},
            observability={"onBreach": [{"type": "email", "target": OWNER}]},
        )
        assert _kinds(_contract(expose, owner=None)) == ["databricks-alert-recipient"]

    def test_validate_reports_the_refusal(self):
        expose = _expose(observability={"onBreach": [{"type": "slack", "channel": "#c"}]})
        errors, _warnings = dbx.validate_databricks_binding(
            _contract(expose), {dbx.WAREHOUSE_ENV: WAREHOUSE}
        )
        assert any("observability.onBreach[0] is a slack alert" in error for error in errors)


class TestOwnerEmail:
    @pytest.mark.parametrize(
        "email",
        [
            "curator library.example.org",
            "curator@library",
            " curator@library.example.org",
            "curator@library.example.org\n",
            "curator\x00@library.example.org",
            "curator@@library.example.org",
            "a@b.org,c@d.org",
            42,
        ],
    )
    def test_an_address_that_cannot_receive_mail_is_refused(self, email):
        assert "databricks-alert-owner-email" in _kinds(_contract(owner=email))

    def test_the_refusal_names_the_field_and_never_echoes_the_value(self):
        compiled = _compiled(_contract(owner="Circulation desk <desk@library.example.org>"))
        (refusal,) = [r for r in compiled.refusals if r.kind == "databricks-alert-owner-email"]

        assert "metadata.owner.email" in str(refusal)
        assert "desk@library.example.org" not in str(refusal)
        assert "Circulation desk" not in str(refusal)
        assert any("a user of this workspace" in step for step in refusal.remediation)

    def test_an_unused_bad_address_is_not_refused(self):
        assert _kinds(_contract(_expose(), owner="not an address")) == []

    @settings(max_examples=200, deadline=None)
    @given(st.text(max_size=40))
    def test_whatever_the_text_it_is_an_address_or_a_refusal(self, text):
        address, problem = alerts.owner_email({"metadata": {"owner": {"email": text}}})
        if address is not None:
            assert address == text and "@" in text
            assert not any(ch.isspace() or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in text)
        else:
            assert problem is not None or text == ""


class TestJobFailureEmail:
    def _job_contract(self, notifications: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        contract = _contract(_expose())
        execution: Dict[str, Any] = {"runtime": {"platform": "databricks"}}
        if notifications is not None:
            execution["notifications"] = notifications
        contract["builds"] = [
            {
                "id": "transform",
                "engine": "dbt",
                "repository": "https://github.com/o/r?tag=v1",
                "outputs": ["loans"],
                "properties": {"model": "loans"},
                "execution": execution,
            }
        ]
        return contract

    def _job(self, contract: Dict[str, Any]) -> Dict[str, Any]:
        compiled = _compiled(contract)
        assert not compiled.refusals, [r.kind for r in compiled.refusals]
        (body,) = compiled.resources["databricks_job"].values()
        return body

    def test_a_job_without_notifications_emails_the_owner_on_failure(self):
        job = self._job(self._job_contract())
        assert job["email_notifications"] == {"on_failure": [OWNER]}

    def test_notifications_the_build_sets_are_kept_as_they_are(self):
        job = self._job(
            self._job_contract(
                [{"type": "email", "target": "desk@library.example.org", "condition": "always"}]
            )
        )
        assert job["email_notifications"] == {
            "on_failure": ["desk@library.example.org"],
            "on_success": ["desk@library.example.org"],
        }

    def test_no_owner_email_leaves_a_job_without_notifications(self):
        contract = self._job_contract()
        del contract["metadata"]["owner"]["email"]
        assert "email_notifications" not in self._job(contract)

    def test_a_bad_owner_email_a_job_would_use_is_refused(self):
        contract = self._job_contract()
        contract["metadata"]["owner"]["email"] = "not an address"
        assert "databricks-alert-owner-email" in _kinds(contract)


class TestApply:
    def test_the_notice_says_who_is_told_and_the_grant_without_the_address(self):
        notices = IAC_PLUGINS["databricks"].plan_notices(_contract())
        (notice,) = [n for n in notices if "owner breach alerts" in n]

        assert "GRANT SELECT ON TABLE system.data_quality_monitoring.table_results" in notice
        assert "forge-cli never grants on system" in notice
        assert "must be a user of this workspace" in notice
        assert OWNER not in notice

    def test_the_plan_lists_the_alert(self):
        actions = dbx.planned_objects(_contract())
        (action,) = [a for a in actions if a["resource_type"] == ALERT]
        assert action == {
            "op": "databricks.owner_alert",
            "resource_type": ALERT,
            "resource_id": "fluid main.circulation.loans data quality",
            "table": "main.circulation.loans",
            "watches": "freshness.status",
        }

    def test_removing_it_deletes_no_data_so_it_is_not_gated(self):
        assert ALERT in engine.RUN_DEFINITION_RESOURCE_TYPES

    def test_a_refused_alert_says_the_owner_must_be_a_workspace_user(self):
        hints = IAC_PLUGINS["databricks"].apply_failure_hints(f"{ALERT}.{KEY}")
        assert any("must be a user of this workspace" in hint for hint in hints)

    def test_a_name_another_alert_holds_is_said_and_not_blamed_on_the_recipient(self):
        # What a workspace answers when a second deployment of one table reaches it.
        detail = (
            "A node of same type ALERT_V2 with name 'fluid main.circulation.loans data "
            "quality.dbalert.json' already exists under parent 3100014455675"
        )
        (hint,) = IAC_PLUGINS["databricks"].apply_failure_hints(f"{ALERT}.{KEY}", detail)
        assert "Another alert of this name is already in the folder" in hint
        assert "recipient" not in hint
        # The same text on a resource that is not an alert says nothing about alerts.
        assert IAC_PLUGINS["databricks"].apply_failure_hints("databricks_job.x", detail) == []

    def test_verify_is_told_which_alerts_to_expect(self):
        (alert,) = dbx.managed_alerts(_contract(), {dbx.WAREHOUSE_ENV: WAREHOUSE})
        assert (alert.display_name, alert.recipient, alert.full_name) == (
            "fluid main.circulation.loans data quality",
            OWNER,
            "main.circulation.loans",
        )

    def test_the_module_is_deterministic(self):
        contract = _contract()
        assert build_module(IAC_PLUGINS["databricks"], contract) == build_module(
            IAC_PLUGINS["databricks"], copy.deepcopy(contract)
        )


@settings(max_examples=100, deadline=None)
@given(st.from_regex(r"\A[a-z][a-z0-9_]{0,20}\Z"))
def test_names_reach_the_query_only_as_quoted_literals(name):
    alert = alerts.OwnerAlert(
        product="library.loans",
        expose_id=name,
        catalog=name,
        schema=name,
        table=name,
        verdict="status",
        recipient=OWNER,
    )
    query = alert.query()
    assert f"catalog_name = '{name}' AND schema_name = '{name}' AND table_name = '{name}'" in query


@pytest.mark.parametrize("hostile", ["o'brien", "a\\' OR 1=1 --", "x\\"])
def test_a_quote_in_a_name_stays_inside_its_literal(hostile):
    alert = alerts.OwnerAlert("p", "e", "main", "circulation", hostile, "status", OWNER)
    assert (
        "table_name = " + "'" + hostile.replace("\\", "\\\\").replace("'", "\\'") + "'"
        in alert.query()
    )


def test_a_control_character_in_a_name_is_refused():
    alert = alerts.OwnerAlert("p", "e", "main", "circulation", "loans\n", "status", OWNER)
    with pytest.raises(ValueError):
        alert.query()


@pytest.mark.parametrize("where", ["id", "exposeId"])
def test_a_control_character_in_an_id_is_refused_before_it_names_an_alert(where):
    # fluid validate's id pattern keeps these out; the alert's summary becomes the email's
    # subject and first line, so the emitter refuses them on its own too.
    contract = _contract()
    if where == "id":
        contract["id"] = "library.loans\nSubject: overdue"
    else:
        contract["exposes"][0]["exposeId"] = "loans\x07"
    compiled = _compiled(contract)

    assert "databricks-alert-name" in [r.kind for r in compiled.refusals]
    assert ALERT not in compiled.resources


def test_on_breach_on_an_expose_no_alert_can_watch_is_refused_not_dropped():
    contract = _contract(
        _expose(qos={"freshnessSLO": "PT1H"}),
        _expose("holds", observability={"onBreach": [{"type": "email", "target": OWNER}]}),
    )
    # A pipeline's table is left out of monitoring: the build creates it after the apply.
    contract["builds"] = [
        {
            "id": "holds_pipeline",
            "engine": "lakeflow",
            "pattern": "embedded-logic",
            "properties": {"sql": "SELECT 1 AS id"},
            "outputs": ["holds"],
        }
    ]
    refusals = [r for r in _compiled(contract).refusals if r.kind == "databricks-alert-recipient"]
    assert any("exposes[1] (holds) observability.onBreach[0]" in str(r) for r in refusals)


def test_an_explicitly_empty_notification_list_opts_out_of_the_owner_default():
    contract = TestJobFailureEmail()._job_contract([])
    assert "email_notifications" not in TestJobFailureEmail()._job(contract)


TEMPLATED = "{{ env.OWNER_EMAIL }}"


class TestATemplatedOwnerEmail:
    """``fluid validate`` reads the contract before its ``{{ env.X }}`` values are rendered: a
    templated owner address or breach target is checked by the emit, once rendered."""

    def _errors(self, contract: Dict[str, Any]) -> List[str]:
        errors, _warnings = dbx.validate_databricks_binding(
            contract, {dbx.WAREHOUSE_ENV: WAREHOUSE}
        )
        return errors

    def test_validate_leaves_a_templated_owner_to_the_rendered_check(self):
        assert self._errors(_contract(owner=TEMPLATED)) == []

    def test_validate_leaves_a_templated_owner_a_job_would_email(self):
        contract = TestJobFailureEmail()._job_contract()
        contract["metadata"]["owner"]["email"] = TEMPLATED
        assert self._errors(contract) == []

    @pytest.mark.parametrize(
        "owner, target", [(TEMPLATED, TEMPLATED), (TEMPLATED, OWNER), (OWNER, TEMPLATED)]
    )
    def test_validate_leaves_a_templated_breach_email(self, owner, target):
        expose = _expose(
            qos={"freshnessSLO": "PT1H"},
            observability={"onBreach": [{"type": "email", "target": target}]},
        )
        assert self._errors(_contract(expose, owner=owner)) == []

    def test_validate_still_refuses_a_literal_address_that_cannot_receive_mail(self):
        errors = self._errors(_contract(owner="not an address"))
        assert any("metadata.owner.email is not one address" in error for error in errors)

    def test_validate_still_refuses_a_breach_entry_that_is_not_an_email(self):
        expose = _expose(
            qos={"freshnessSLO": "PT1H"},
            observability={"onBreach": [{"type": "slack", "channel": "#c"}]},
        )
        errors = self._errors(_contract(expose, owner=TEMPLATED))
        assert any("observability.onBreach[0] is a slack alert" in error for error in errors)

    def test_the_emit_still_refuses_a_rendered_owner_that_cannot_receive_mail(self):
        # generate iac, plan and apply render {{ env.X }} first; the emit is not validating.
        assert "databricks-alert-owner-email" in _kinds(_contract(owner="not an address"))


class TestATemplatedOwnerEmailOnTheCommandLine:
    """The commands as a user runs them, with the address in ``OWNER_EMAIL``."""

    def _run(self, tmp_path, monkeypatch, address: str, *argv: str) -> int:
        from fluid_build.cli import main

        monkeypatch.setenv("OWNER_EMAIL", address)
        monkeypatch.chdir(tmp_path)
        path = tmp_path / "contract.fluid.yaml"
        contract = _contract(owner=TEMPLATED)
        contract["fluidVersion"] = "0.7.5"
        contract["metadata"]["layer"] = "Gold"
        path.write_text(json.dumps(contract), encoding="utf-8")
        return main([arg.format(path=str(path), out=str(tmp_path / "iac")) for arg in argv])

    def test_validate_accepts_it(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, OWNER, "validate", "{path}") == 0

    def test_generate_iac_still_refuses_a_rendered_address_that_cannot_receive_mail(
        self, tmp_path, monkeypatch, capsys
    ):
        rc = self._run(
            tmp_path, monkeypatch, "not an address", "generate", "iac", "{path}", "--out", "{out}"
        )
        assert rc != 0
        captured = capsys.readouterr()
        assert "metadata.owner.email is not one address" in captured.out + captured.err
        assert "not an address" not in (captured.out + captured.err).replace(
            "is not one address", ""
        )
