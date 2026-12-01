# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test --results-alert``: folder parsing, the alert's query and body, and
ensure_alert's create, update and unchanged flows against a fake client, plus one run
against the Databricks stand-in through the real SDK."""

from __future__ import annotations

import argparse
import copy
import logging
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fluid_build.cli import _test_alert_databricks as alert
from fluid_build.cli import test as fluid_test
from fluid_build.cli._common import CLIError

TABLE = ("main", "dq", "results")
REF = "`main`.`dq`.`results`"
FOLDER = "/Workspace/Shared/fluid/alerts"
PRODUCT = "library.loans"
NAME = "fluid library.loans: failed checks"
OWNER = "ada@example.org"
CONTRACT = {"id": PRODUCT, "metadata": {"owner": {"email": OWNER}}}
FAKE_TOKEN = "fake-test-token-0000"  # pragma: allowlist secret
LOG = logging.getLogger("t")


# ------------------------------------------------------------ folder parsing


def test_parse_folder_keeps_a_valid_folder():
    assert alert.parse_alert_folder(FOLDER) == FOLDER


def test_parse_folder_strips_one_trailing_slash():
    assert alert.parse_alert_folder(FOLDER + "/") == FOLDER


def test_parse_folder_accepts_a_single_segment():
    assert alert.parse_alert_folder("/alerts") == "/alerts"


@pytest.mark.parametrize(
    "bad",
    [
        "Workspace/Shared",
        "/",
        "//",
        "/Workspace//x",
        "/Workspace/../x",
        "/Workspace/./x",
        "/Workspace/a\\b",
        "/Workspace/a\x00b",
        "/Workspace/a\nb",
        "",
        None,
    ],
)
def test_parse_folder_rejects(bad):
    with pytest.raises(CLIError) as ei:
        alert.parse_alert_folder(bad)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_invalid"


# ------------------------------------------------------------------ the body


def test_query_text_is_exact():
    assert alert.alert_query(TABLE, PRODUCT) == (
        f"SELECT count(*) AS failed FROM {REF} WHERE product_id = 'library.loans' "
        f"AND NOT passed AND run_time = (SELECT MAX(run_time) FROM {REF} "
        "WHERE product_id = 'library.loans')"
    )


def test_query_escapes_a_quote_and_a_backslash():
    sql = alert.alert_query(TABLE, "o'brien\\x")
    assert sql.count("'o\\'brien\\\\x'") == 2


def test_query_refuses_a_control_character():
    with pytest.raises(ValueError):
        alert.alert_query(TABLE, "a\nb")


@given(st.text(alphabet=st.characters(blacklist_categories=("Cc", "Cs")), min_size=1, max_size=30))
def test_product_id_only_appears_inside_the_quoted_literal(product):
    sql = alert.alert_query(TABLE, product)
    literal = "'" + product.replace("\\", "\\\\").replace("'", "\\'") + "'"
    template = alert.alert_query(TABLE, "x").replace("'x'", "@@")
    assert sql == template.replace("@@", literal)


def test_body_follows_the_owner_alert_settings():
    body = alert.alert_body(TABLE, PRODUCT, OWNER, "wh", FOLDER)
    assert body["display_name"] == NAME and body["parent_path"] == FOLDER
    assert body["warehouse_id"] == "wh" and "run_as" not in body
    assert body["evaluation"] == {
        "source": {"name": "failed"},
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
    assert PRODUCT in body["custom_summary"] and "failed checks" in body["custom_summary"]


# --------------------------------------------------------------- fake workspace


class NotFound(Exception):
    status_code = 404


class FakeApi:
    """Lists ``pages`` of alerts (token = next page index) and records every call."""

    def __init__(self, pages=None, by_id=None, fail=None):
        self.pages = pages if pages is not None else [[]]
        self.by_id = by_id or {}
        self.fail = fail or {}
        self.calls = []

    def do(self, method, path, query=None, body=None, **kw):
        self.calls.append((method, path, query, body))
        if (method, path) in self.fail:
            raise self.fail[(method, path)]
        if (method, path) == ("GET", alert.ALERTS_PATH):
            index = int((query or {}).get("page_token") or 0)
            doc = {"alerts": self.pages[index]}
            if index + 1 < len(self.pages):
                doc["next_page_token"] = str(index + 1)
            return doc
        if method == "GET" and path.startswith(alert.ALERTS_PATH + "/"):
            return self.by_id[path.rsplit("/", 1)[1]]
        if (method, path) == ("POST", alert.MKDIRS_PATH):
            return {}
        if (method, path) == ("POST", alert.ALERTS_PATH):
            return {"id": "new-1"}
        if method == "PATCH":
            return {}
        raise AssertionError(f"unexpected {method} {path}")

    def verbs(self):
        return [(c[0], c[1]) for c in self.calls]


class FakeClient:
    def __init__(self, api):
        self.api_client = api
        self.config = SimpleNamespace(host="https://adb-1.azuredatabricks.net/")


def ensure(api, contract=None, folder=FOLDER, **kw):
    return alert.ensure_alert(
        folder,
        TABLE,
        CONTRACT if contract is None else contract,
        client_factory=lambda: FakeClient(api),
        warehouse_id="wh",
        **kw,
    )


def stored(**over):
    doc = alert.alert_body(TABLE, PRODUCT, OWNER, "wh", FOLDER)
    doc.update({"id": "a-1", "lifecycle_state": "ACTIVE", "owner_user_name": "someone"})
    doc["evaluation"]["state"] = "OK"
    doc["evaluation"]["notification"]["effective_retrigger_seconds"] = 86400
    doc.update(over)
    return doc


def patch_call(api):
    return [c for c in api.calls if c[0] == "PATCH"][0]


# -------------------------------------------------------------- create / same


def test_missing_alert_is_created_after_the_folder(capsys):
    api = FakeApi()
    result = ensure(api)
    assert result["action"] == "created"
    assert api.verbs() == [
        ("GET", alert.ALERTS_PATH),
        ("POST", alert.MKDIRS_PATH),
        ("POST", alert.ALERTS_PATH),
    ]
    assert api.calls[1][3] == {"path": FOLDER}
    assert api.calls[0][2] == {"page_size": 100}
    assert api.calls[2][3] == alert.alert_body(TABLE, PRODUCT, OWNER, "wh", FOLDER)
    err = capsys.readouterr()
    assert err.out == "" and f"Alert created: {FOLDER}/{NAME}" in err.err


def test_same_definition_is_left_alone(capsys):
    api = FakeApi(pages=[[stored()]])
    assert ensure(api)["action"] == "unchanged"
    assert api.verbs() == [("GET", alert.ALERTS_PATH)]
    assert f"Alert unchanged: {FOLDER}/{NAME}" in capsys.readouterr().err


# ------------------------------------------------------------------- updates


def test_other_recipient_is_replaced(capsys):
    other = stored()
    other["evaluation"]["notification"]["subscriptions"] = [{"user_email": "old@example.org"}]
    api = FakeApi(pages=[[other]])
    assert ensure(api)["action"] == "updated"
    _method, path, query, body = patch_call(api)
    assert path == f"{alert.ALERTS_PATH}/a-1" and query == {"update_mask": "evaluation"}
    assert body["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]
    err = capsys.readouterr().err
    assert f"Alert updated: {FOLDER}/{NAME} (replaced: recipients;" in err
    assert "edits made in the workspace are replaced" in err


def test_recipient_comparison_ignores_case():
    other = stored()
    other["evaluation"]["notification"]["subscriptions"] = [{"user_email": OWNER.upper()}]
    assert ensure(FakeApi(pages=[[other]]))["action"] == "unchanged"


def test_other_query_is_replaced(capsys):
    api = FakeApi(pages=[[stored(query_text="SELECT 1")]])
    assert ensure(api)["action"] == "updated"
    _m, _p, query, body = patch_call(api)
    assert query == {"update_mask": "query_text"}
    assert body == {"query_text": alert.alert_query(TABLE, PRODUCT)}
    assert "(replaced: query;" in capsys.readouterr().err


def test_other_warehouse_is_replaced(capsys):
    api = FakeApi(pages=[[stored(warehouse_id="other")]])
    assert ensure(api)["action"] == "updated"
    _m, _p, query, body = patch_call(api)
    assert query == {"update_mask": "warehouse_id"} and body == {"warehouse_id": "wh"}
    assert "(replaced: warehouse;" in capsys.readouterr().err


def test_other_evaluation_schedule_and_summary_are_replaced(capsys):
    doc = stored(custom_summary="old")
    doc["evaluation"]["comparison_operator"] = "LESS_THAN"
    doc["schedule"]["quartz_cron_schedule"] = "0 0 6 * * ?"
    api = FakeApi(pages=[[doc]])
    ensure(api)
    _m, _p, query, _b = patch_call(api)
    assert sorted(query["update_mask"].split(",")) == ["custom_summary", "evaluation", "schedule"]
    err = capsys.readouterr().err
    assert "evaluation" in err and "schedule" in err and "summary" in err


def test_several_changes_name_each_one_in_the_mask(capsys):
    other = stored(query_text="SELECT 1")
    other["evaluation"]["notification"]["subscriptions"] = [{"user_email": "old@example.org"}]
    api = FakeApi(pages=[[other]])
    ensure(api)
    assert sorted(patch_call(api)[2]["update_mask"].split(",")) == ["evaluation", "query_text"]
    assert "(replaced: recipients, query;" in capsys.readouterr().err


def test_a_paused_alert_stays_paused_with_a_current_definition(capsys):
    doc = stored(query_text="SELECT 1")
    doc["schedule"]["pause_status"] = "PAUSED"
    api = FakeApi(pages=[[doc]])
    assert ensure(api)["action"] == "updated"
    assert "schedule" not in patch_call(api)[3]
    assert "UNPAUSED" not in repr(api.calls[1:])
    err = capsys.readouterr().err
    assert "paused" in err and "resume it in the workspace" in err


def test_a_paused_schedule_change_keeps_the_pause():
    doc = stored()
    doc["schedule"].update({"quartz_cron_schedule": "0 0 6 * * ?", "pause_status": "PAUSED"})
    api = FakeApi(pages=[[doc]])
    ensure(api)
    assert patch_call(api)[3]["schedule"]["pause_status"] == "PAUSED"


def test_a_paused_unchanged_alert_says_so(capsys):
    doc = stored()
    doc["schedule"]["pause_status"] = "PAUSED"
    api = FakeApi(pages=[[doc]])
    assert ensure(api)["action"] == "unchanged"
    assert "PATCH" not in [v[0] for v in api.verbs()]
    assert "resume it in the workspace" in capsys.readouterr().err


# -------------------------------------------------------------------- lookup


def test_a_trashed_match_is_ignored():
    api = FakeApi(pages=[[stored(lifecycle_state="DELETED")]])
    assert ensure(api)["action"] == "created"


def test_a_match_in_another_folder_is_ignored():
    api = FakeApi(pages=[[stored(parent_path="/Workspace/Shared/elsewhere")]])
    assert ensure(api)["action"] == "created"


def test_an_alert_of_another_name_is_ignored():
    api = FakeApi(pages=[[stored(display_name="fluid other: failed checks")]])
    assert ensure(api)["action"] == "created"


@pytest.mark.parametrize(
    "listed, flag",
    [
        ("/Shared/fluid/alerts", FOLDER),
        (FOLDER + "/", FOLDER),
        (FOLDER, "/Shared/fluid/alerts"),
        (FOLDER, FOLDER + "/"),
    ],
)
def test_workspace_prefix_and_trailing_slash_are_the_same_folder(listed, flag):
    api = FakeApi(pages=[[stored(parent_path=listed)]])
    assert ensure(api, folder=flag)["action"] == "unchanged"


def test_parent_path_is_read_by_get_when_the_list_omits_it():
    entry = stored()
    entry.pop("parent_path")
    api = FakeApi(pages=[[entry]], by_id={"a-1": stored()})
    assert ensure(api)["action"] == "unchanged"
    assert ("GET", f"{alert.ALERTS_PATH}/a-1") in api.verbs()


def test_parent_path_by_get_in_another_folder_is_ignored():
    entry = stored()
    entry.pop("parent_path")
    api = FakeApi(pages=[[entry]], by_id={"a-1": stored(parent_path="/Workspace/else")})
    assert ensure(api)["action"] == "created"


def test_a_match_on_a_later_page_is_found():
    api = FakeApi(pages=[[stored(display_name="x")], [stored()]])
    assert ensure(api)["action"] == "unchanged"
    assert api.calls[1][2] == {"page_size": 100, "page_token": "1"}


def test_several_matches_are_refused_and_nothing_is_written():
    twin = copy.deepcopy(stored())
    twin["id"] = "a-2"
    api = FakeApi(pages=[[stored(), twin]])
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == "test_results_alert_duplicate"
    assert {v[0] for v in api.verbs()} == {"GET"}


def test_reaching_the_page_bound_with_more_pages_refuses_and_creates_nothing(monkeypatch):
    monkeypatch.setattr(alert, "MAX_LIST_PAGES", 2)
    api = FakeApi(pages=[[], [], [], []])
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == "test_results_alert_list_too_long"
    assert {v[0] for v in api.verbs()} == {"GET"} and len(api.calls) == 2


def test_the_last_page_at_the_bound_is_not_refused(monkeypatch):
    monkeypatch.setattr(alert, "MAX_LIST_PAGES", 2)
    assert ensure(FakeApi(pages=[[], []]))["action"] == "created"


def test_a_repeated_token_ends_the_scan_with_a_refusal():
    class Looping(FakeApi):
        def do(self, method, path, query=None, body=None, **kw):
            if (method, path) == ("GET", alert.ALERTS_PATH):
                self.calls.append((method, path, query, body))
                return {"alerts": [], "next_page_token": "same"}
            return super().do(method, path, query=query, body=body)

    api = Looping()
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.event == "test_results_alert_list_too_long"
    assert {v[0] for v in api.verbs()} == {"GET"}


# -------------------------------------------------------------------- errors


def test_a_server_error_is_one_scrubbed_failure(monkeypatch):
    monkeypatch.setenv("DATABRICKS_TOKEN", FAKE_TOKEN)
    api = FakeApi(fail={("POST", alert.ALERTS_PATH): PermissionError(f"denied for {FAKE_TOKEN}")})
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == "test_results_alert_failed"
    error = ei.value.context["error"]
    assert error.startswith("PermissionError:") and FAKE_TOKEN not in error


def test_without_the_sdk_the_failure_names_the_extra():
    def no_sdk():
        raise ModuleNotFoundError("No module named 'databricks'")

    with pytest.raises(CLIError) as ei:
        alert.ensure_alert(FOLDER, TABLE, CONTRACT, client_factory=no_sdk, warehouse_id="wh")
    assert ei.value.event == "test_results_alert_failed"
    assert "data-product-forge[databricks]" in ei.value.context["fix"]


def test_invalid_folder_is_rejected_before_any_call():
    api = FakeApi()
    with pytest.raises(CLIError) as ei:
        ensure(api, folder="relative")
    assert ei.value.exit_code == 2 and api.calls == []


@pytest.mark.parametrize(
    "contract",
    [
        {"id": PRODUCT},
        {"id": PRODUCT, "metadata": {"owner": {"email": "not an address"}}},
        {"id": PRODUCT, "metadata": {"owner": {"email": 5}}},
    ],
)
def test_ensure_refuses_a_missing_or_bad_owner_before_any_call(contract):
    api = FakeApi()
    with pytest.raises(CLIError) as ei:
        ensure(api, contract=contract)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_needs_owner"
    assert api.calls == []


# ----------------------------------------------------- flags, before any test


def args_for(path, **kw):
    ns = dict(
        contract=str(path),
        engine="native",
        results_table=None,
        results_dashboard=None,
        results_alert=None,
    )
    ns.update(kw)
    return argparse.Namespace(**ns)


@pytest.fixture
def no_validator(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("validation must not start")

    monkeypatch.setattr("fluid_build.cli.contract_validation.ContractValidator", boom)


def write(tmp_path, owner):
    p = tmp_path / "contract.fluid.yaml"
    text = "fluidVersion: 0.7.3\nid: x\n"
    if owner is not None:
        text += f"metadata:\n  owner:\n    email: {owner}\n"
    p.write_text(text, encoding="utf-8")
    return p


def test_alert_without_a_table_is_refused(tmp_path, no_validator):
    with pytest.raises(CLIError) as ei:
        fluid_test.run(args_for(write(tmp_path, OWNER), results_alert=FOLDER), LOG)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_needs_table"


@pytest.mark.parametrize("bad", ["relative", "/a/../b", "/"])
def test_a_bad_folder_fails_before_any_test(tmp_path, no_validator, bad):
    args = args_for(write(tmp_path, OWNER), results_table="c.s.t", results_alert=bad)
    with pytest.raises(CLIError) as ei:
        fluid_test.run(args, LOG)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_invalid"


@pytest.mark.parametrize("owner", [None, "'not an address'"])
def test_a_missing_or_bad_owner_fails_before_any_test(tmp_path, no_validator, owner):
    args = args_for(write(tmp_path, owner), results_table="c.s.t", results_alert=FOLDER)
    with pytest.raises(CLIError) as ei:
        fluid_test.run(args, LOG)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_needs_owner"


def test_a_good_owner_passes_the_early_check(tmp_path):
    path = write(tmp_path, OWNER)
    options = fluid_test._results_options(
        args_for(path, results_table="c.s.t", results_alert=FOLDER), path
    )
    assert options == ("c.s.t", None, FOLDER)


def test_the_alert_is_made_after_the_results_and_the_run_contract_is_checked(monkeypatch):
    order = []
    monkeypatch.setattr(
        "fluid_build.cli._test_results_databricks.write_results",
        lambda *a, **k: order.append("results"),
    )

    def fake_ensure(folder, table, contract, **kw):
        order.append(("alert", folder, table, kw["product_id"]))

    monkeypatch.setattr("fluid_build.cli._test_alert_databricks.ensure_alert", fake_ensure)
    report = SimpleNamespace(contract_id=PRODUCT)
    fluid_test._write_results(report, CONTRACT, "main.dq.results", None, FOLDER)
    assert order == ["results", ("alert", FOLDER, TABLE, PRODUCT)]


def test_the_run_contract_without_an_owner_is_refused_after_the_results(monkeypatch):
    written = []
    monkeypatch.setattr(
        "fluid_build.cli._test_results_databricks.write_results",
        lambda *a, **k: written.append(1),
    )
    report = SimpleNamespace(contract_id=PRODUCT)
    with pytest.raises(CLIError) as ei:
        fluid_test._write_results(report, {"id": PRODUCT}, "main.dq.results", None, FOLDER)
    assert written == [1] and ei.value.event == "test_results_alert_needs_owner"


# ------------------------------------------------- the real SDK, the stand-in


def test_the_real_sdk_creates_keeps_and_updates_the_alert(tmp_path, monkeypatch):
    pytest.importorskip("databricks.sdk")
    from tests.iac._fake_databricks import FakeDatabricks

    fake = FakeDatabricks().start()
    try:
        for name in ("DATABRICKS_CONFIG_PROFILE", "DATABRICKS_AUTH_TYPE", "DATABRICKS_CLIENT_ID"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("DATABRICKS_HOST", fake.endpoint)
        monkeypatch.setenv("DATABRICKS_TOKEN", FAKE_TOKEN)

        def run(contract=CONTRACT, warehouse="wh-1"):
            return alert.ensure_alert(
                FOLDER + "/", TABLE, contract, product_id=PRODUCT, warehouse_id=warehouse
            )

        assert run()["action"] == "created"
        assert FOLDER in fake.workspace_dirs
        [(alert_id, doc)] = fake.alerts.items()
        assert doc["display_name"] == NAME and doc["parent_path"] == FOLDER
        assert doc["query_text"] == alert.alert_query(TABLE, PRODUCT)
        assert doc["warehouse_id"] == "wh-1"
        assert doc["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]

        assert run()["action"] == "unchanged"
        assert list(fake.alerts) == [alert_id]

        other = {"id": PRODUCT, "metadata": {"owner": {"email": "grace@example.org"}}}
        assert run(contract=other, warehouse="wh-2")["action"] == "updated"
        assert list(fake.alerts) == [alert_id]
        doc = fake.alerts[alert_id]
        assert doc["warehouse_id"] == "wh-2"
        assert doc["evaluation"]["notification"]["subscriptions"] == [
            {"user_email": "grace@example.org"}
        ]
        assert doc["schedule"]["pause_status"] == "UNPAUSED"
        assert run(contract=other, warehouse="wh-2")["action"] == "unchanged"
    finally:
        fake.stop()
