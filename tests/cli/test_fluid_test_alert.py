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
FOLDER = "/Workspace/Users/ci@example.org/fluid alerts"
#: ``FOLDER`` as the workspace reads a path back: without ``/Workspace``.
BARE = "/Users/ci@example.org/fluid alerts"
PRODUCT = "library.loans"
NAME = "fluid library.loans: failed checks (main.dq.results)"
#: What releases before the results table was part of the name called the same alert.
EARLIER = "fluid library.loans: failed checks"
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
        "Workspace/Users/x",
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


#: The folder's ``workspace/get-status``: a directory, by its object id.
FOLDER_STATUS = {"object_type": "DIRECTORY", "object_id": 7, "path": BARE}
ACL_PATH = "/api/2.0/permissions/directories/7"
_ADMINS = {"group_name": "admins", "all_permissions": [{"permission_level": "CAN_MANAGE"}]}


def acl_of(*entries):
    """A folder's permissions as the Permissions API answers: admins, then ``entries``."""
    return {"object_type": "directory", "access_control_list": [_ADMINS, *entries]}


def group(name, level, inherited=True):
    return {
        "group_name": name,
        "all_permissions": [{"permission_level": level, "inherited": inherited}],
    }


#: Only the identity that runs fluid test (and admins) may change the folder: its home folder.
OWN_FOLDER_ACL = acl_of(
    {"user_name": "ci@example.org", "all_permissions": [{"permission_level": "CAN_MANAGE"}]}
)


class FakeApi:
    """Lists ``pages`` of alerts (token = next page index) and records every call."""

    def __init__(
        self, pages=None, by_id=None, fail=None, status=None, acl=OWN_FOLDER_ACL, missing=()
    ):
        self.missing = set(missing)  # folders (as the workspace reads them) that do not exist
        self.pages = pages if pages is not None else [[]]
        self.by_id = by_id or {}
        self.fail = fail or {}
        self.status = FOLDER_STATUS if status is None else status
        self.acl = acl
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
            self.missing.discard(body["path"])
            return {}
        if (method, path) == ("GET", "/api/2.0/workspace/get-status"):
            if (query or {}).get("path") in self.missing:
                raise NotFound("RESOURCE_DOES_NOT_EXIST")
            return self.status
        if (method, path) == ("GET", ACL_PATH):
            return self.acl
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


def ensure(api, contract=None, folder=FOLDER, table=TABLE, **kw):
    return alert.ensure_alert(
        folder,
        table,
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


class Workspace(FakeApi):
    """A workspace that keeps what is created and updated, so runs can follow each other."""

    def __init__(self, *alerts, **kw):
        super().__init__(pages=[list(alerts)], **kw)
        self.alerts = self.pages[0]

    def do(self, method, path, query=None, body=None, **kw):
        result = super().do(method, path, query, body, **kw)
        if (method, path) == ("POST", alert.ALERTS_PATH):
            made = {**copy.deepcopy(body), "id": f"new-{len(self.alerts) + 1}"}
            made["lifecycle_state"] = "ACTIVE"
            self.alerts.append(made)
            return {"id": made["id"]}
        if method == "PATCH":
            target = next(a for a in self.alerts if path.endswith("/" + a["id"]))
            for field in query["update_mask"].split(","):
                target[field] = copy.deepcopy(body[field])
        return result

    def names(self):
        return sorted(a["display_name"] for a in self.alerts)


def earlier(table=TABLE, alert_id="a-1", **over):
    """The alert an earlier release made over ``table``: named after the product alone."""
    return stored(
        display_name=EARLIER, id=alert_id, query_text=alert.alert_query(table, PRODUCT), **over
    )


# -------------------------------------------------------------- create / same


def test_missing_alert_is_created_after_the_folder(capsys):
    api = FakeApi()
    result = ensure(api)
    assert result["action"] == "created"
    assert api.verbs() == [
        ("GET", alert.ALERTS_PATH),
        ("GET", "/api/2.0/workspace/get-status"),
        ("POST", alert.MKDIRS_PATH),
        ("GET", "/api/2.0/workspace/get-status"),
        ("GET", ACL_PATH),
        ("POST", alert.ALERTS_PATH),
    ]
    assert api.calls[2][3] == {"path": BARE}
    assert api.calls[3][2] == {"path": BARE}
    assert api.calls[0][2] == {"page_size": 100}
    assert api.calls[5][3] == alert.alert_body(TABLE, PRODUCT, OWNER, "wh", FOLDER)
    err = capsys.readouterr()
    assert err.out == "" and f"Alert created: {FOLDER}/{NAME}" in err.err


def test_same_definition_is_left_alone(capsys):
    api = FakeApi(pages=[[stored()]])
    assert ensure(api)["action"] == "unchanged"
    assert api.verbs() == [
        ("GET", alert.ALERTS_PATH),
        ("GET", "/api/2.0/workspace/get-status"),
        ("GET", ACL_PATH),
    ]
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
        (BARE, FOLDER),
        (FOLDER + "/", FOLDER),
        (FOLDER, BARE),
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
    assert ei.value.exit_code == 1 and ei.value.event == "test_results_alert_needs_owner"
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


@pytest.mark.parametrize("shared", ["/Workspace/Shared/fluid alerts", "/Shared"])
def test_a_shared_folder_fails_before_any_test(tmp_path, no_validator, shared):
    """``no_validator`` fails the run if any test starts: the refusal comes first."""
    args = args_for(write(tmp_path, OWNER), results_table="c.s.t", results_alert=shared)
    with pytest.raises(CLIError) as ei:
        fluid_test.run(args, LOG)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_unsafe_folder"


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
    assert ei.value.exit_code == 1


# ------------------------------------------------------------ fix round


def test_owner_address_is_never_in_the_error_text(monkeypatch):
    monkeypatch.setenv("DATABRICKS_TOKEN", FAKE_TOKEN)
    err = RuntimeError(f"user_email {OWNER.upper()} is not a member of this workspace; {OWNER}")
    api = FakeApi(fail={("POST", alert.ALERTS_PATH): err})
    with pytest.raises(CLIError) as ei:
        ensure(api)
    text = ei.value.context["error"]
    assert OWNER.casefold() not in text.casefold()
    assert "metadata.owner.email" in text


def write_with_overlay(tmp_path, base_owner, overlay_text):
    p = write(tmp_path, base_owner)
    (tmp_path / "overlays").mkdir()
    (tmp_path / "overlays" / "prod.yaml").write_text(overlay_text, encoding="utf-8")
    return p


def test_an_overlay_that_adds_the_owner_passes_the_early_check(tmp_path):
    path = write_with_overlay(tmp_path, None, f"metadata:\n  owner:\n    email: {OWNER}\n")
    args = args_for(path, results_table="c.s.t", results_alert=FOLDER, env="prod")
    assert fluid_test._results_options(args, path)[2] == FOLDER


def test_an_overlay_that_removes_the_owner_is_refused_early(tmp_path, no_validator):
    path = write_with_overlay(tmp_path, OWNER, "metadata:\n  owner:\n    email: null\n")
    args = args_for(path, results_table="c.s.t", results_alert=FOLDER, env="prod")
    with pytest.raises(CLIError) as ei:
        fluid_test.run(args, LOG)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_needs_owner"


BAD_IDS = [None, 5, "", "a b", "a\nb", "ab\n", "${x}", "-lead", "trail-", "a'b", "a/b"]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_ensure_refuses_a_bad_product_id_before_any_call(bad):
    contract = {"metadata": CONTRACT["metadata"]}
    if bad is not None:
        contract["id"] = bad
    api = FakeApi()
    with pytest.raises(CLIError) as ei:
        ensure(api, contract=contract)
    assert ei.value.exit_code == 1 and ei.value.event == "test_results_alert_product_id"
    assert "\n" not in repr(ei.value.context) or bad != "a\nb"
    assert api.calls == []


@pytest.mark.parametrize("good", ["x", "a.b-c_d", "_a", "gold.hr.employee_360_v1"])
def test_good_product_ids_are_accepted(good):
    contract = {"id": good, "metadata": CONTRACT["metadata"]}
    assert ensure(FakeApi(), contract=contract)["action"] == "created"


def test_a_product_id_that_differs_from_the_results_rows_is_refused():
    with pytest.raises(CLIError) as ei:
        ensure(FakeApi(), product_id="other")
    assert ei.value.event == "test_results_alert_product_id"


@pytest.mark.parametrize("bad", ["a\nb", "${x}"])
def test_a_bad_product_id_fails_before_any_test(tmp_path, no_validator, bad):
    p = tmp_path / "contract.fluid.yaml"
    p.write_text(
        f'fluidVersion: 0.7.3\nid: "{bad.encode("unicode_escape").decode()}"\n'
        f"metadata:\n  owner:\n    email: {OWNER}\n",
        encoding="utf-8",
    )
    args = args_for(p, results_table="c.s.t", results_alert=FOLDER)
    with pytest.raises(CLIError) as ei:
        fluid_test.run(args, LOG)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_product_id"
    assert "\n" not in repr(ei.value.context)


def test_a_different_aggregation_is_replaced():
    doc = stored()
    doc["evaluation"]["source"]["aggregation"] = "MAX"
    api = FakeApi(pages=[[doc]])
    assert ensure(api)["action"] == "updated"
    assert patch_call(api)[2] == {"update_mask": "evaluation"}


def test_the_same_alert_on_two_pages_is_one_match():
    api = FakeApi(pages=[[stored()], [stored()]])
    assert ensure(api)["action"] == "unchanged"


def test_a_match_that_is_gone_when_read_is_skipped():
    entry = stored()
    entry.pop("parent_path")
    api = FakeApi(pages=[[entry]], fail={("GET", f"{alert.ALERTS_PATH}/a-1"): NotFound("gone")})
    assert ensure(api)["action"] == "created"


def test_a_match_trashed_when_read_is_skipped():
    listed = stored()
    listed.pop("parent_path")
    trashed = {**stored(), "lifecycle_state": "DELETED"}
    api = FakeApi(pages=[[listed]], by_id={"a-1": trashed})
    assert ensure(api)["action"] == "created"


def test_a_stored_alert_with_server_added_fields_is_unchanged():
    doc = stored()
    doc.update(
        {
            "effective_run_as": {"user_name": "svc"},
            "create_time": "2026-11-30T00:00:00Z",
            "update_time": "2026-11-30T00:00:00Z",
        }
    )
    ev = doc["evaluation"]
    ev["last_evaluated_at"] = "2026-11-30T01:00:00Z"
    ev["source"]["display"] = "failed"
    ev["notification"]["retrigger_seconds"] = "86400"
    ev["threshold"] = {"value": {"double_value": 0.0}}
    api = FakeApi(pages=[[doc]])
    assert ensure(api)["action"] == "unchanged"
    assert "PATCH" not in [v[0] for v in api.verbs()]


def run_write(monkeypatch, dashboard=None, alert_error=None):
    order = []
    monkeypatch.setattr(
        "fluid_build.cli._test_results_databricks.write_results",
        lambda *a, **k: order.append("results"),
    )

    def fake_dash(*a, **k):
        order.append("dashboard")
        if dashboard:
            raise dashboard

    def fake_alert(*a, **k):
        order.append("alert")
        if alert_error:
            raise alert_error

    monkeypatch.setattr("fluid_build.cli._test_dashboard_databricks.ensure_dashboard", fake_dash)
    monkeypatch.setattr("fluid_build.cli._test_alert_databricks.ensure_alert", fake_alert)
    report = SimpleNamespace(contract_id=PRODUCT)
    return order, lambda: fluid_test._write_results(
        report, CONTRACT, "main.dq.results", "/Workspace/a/b", FOLDER
    )


def test_a_failed_dashboard_does_not_skip_the_alert(monkeypatch):
    order, go = run_write(monkeypatch, dashboard=CLIError(1, "test_results_dashboard_failed", {}))
    with pytest.raises(CLIError) as ei:
        go()
    assert order == ["results", "dashboard", "alert"]
    assert ei.value.event == "test_results_dashboard_failed"


def test_two_failures_raise_the_first_and_name_the_second(monkeypatch, capsys):
    order, go = run_write(
        monkeypatch,
        dashboard=CLIError(1, "test_results_dashboard_failed", {}),
        alert_error=CLIError(1, "test_results_alert_failed", {}),
    )
    with pytest.raises(CLIError) as ei:
        go()
    assert ei.value.event == "test_results_dashboard_failed"
    assert "test_results_alert_failed" in capsys.readouterr().err


def test_a_failed_alert_alone_is_raised(monkeypatch):
    order, go = run_write(monkeypatch, alert_error=CLIError(1, "test_results_alert_failed", {}))
    with pytest.raises(CLIError) as ei:
        go()
    assert order == ["results", "dashboard", "alert"]
    assert ei.value.event == "test_results_alert_failed"


def test_the_help_says_whose_identity_the_alert_runs_as():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    fluid_test.register(sub)
    text = " ".join(
        a.help for a in sub.choices["test"]._actions if "--results-alert" in a.option_strings
    )
    assert "identity" in text and "trusted" in text


def test_a_long_error_keeps_no_cut_off_prefix_of_the_address(monkeypatch):
    long_owner = "very.long.owner.name@library.example.org"
    contract = {"id": PRODUCT, "metadata": {"owner": {"email": long_owner}}}
    err = RuntimeError("x" * 360 + f"{long_owner} is not a member")
    api = FakeApi(fail={("POST", alert.ALERTS_PATH): err})
    with pytest.raises(CLIError) as ei:
        ensure(api, contract=contract)
    assert "very.long.owner" not in ei.value.context["error"]


def test_an_env_template_owner_is_resolved_for_the_early_check(tmp_path, monkeypatch):
    path = write(tmp_path, '"{{ env.FLUID_TEST_OWNER_EMAIL }}"')
    args = args_for(path, results_table="c.s.t", results_alert=FOLDER)
    monkeypatch.setenv("FLUID_TEST_OWNER_EMAIL", OWNER)
    assert fluid_test._results_options(args, path)[2] == FOLDER


def test_an_unset_env_template_owner_is_refused_early(tmp_path, monkeypatch):
    path = write(tmp_path, '"{{ env.FLUID_TEST_OWNER_EMAIL }}"')
    args = args_for(path, results_table="c.s.t", results_alert=FOLDER)
    monkeypatch.delenv("FLUID_TEST_OWNER_EMAIL", raising=False)
    with pytest.raises(CLIError) as ei:
        fluid_test._results_options(args, path)
    assert ei.value.exit_code == 2 and ei.value.event == "test_results_alert_needs_owner"


def test_the_early_checks_still_exit_2():
    with pytest.raises(CLIError) as ei:
        alert.require_product_id({"id": "ab\n"}, FOLDER)
    assert ei.value.exit_code == 2


def test_examples_do_not_point_at_the_shared_folder():
    from fluid_build import _error_catalog

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    fluid_test.register(sub)
    tp = sub.choices["test"]
    text = " ".join(a.help or "" for a in tp._actions if "--results-alert" in a.option_strings)
    assert "e.g. /Workspace/Shared" not in text and "/Workspace/Shared/fluid" not in text
    assert "refuses /Workspace/Shared and any folder every workspace user can edit" in text
    example = [ln for ln in (tp.epilog or "").splitlines() if "--results-alert" in ln]
    assert example and "/Workspace/Shared" not in example[0].split("--results-alert")[1]
    with pytest.raises(CLIError) as ei:
        alert.parse_alert_folder("relative")
    assert "/Workspace/Shared" not in ei.value.context["expected"]
    entry = " ".join(_error_catalog._GUIDANCE["test_results_alert_invalid"][0])
    assert "/Workspace/Shared" not in entry


# ------------------------------------------------ who may change the folder

UNSAFE = "test_results_alert_unsafe_folder"


class Denied(Exception):
    status_code = 403


@pytest.mark.parametrize(
    "folder",
    [
        "/Workspace/Shared",
        "/Workspace/Shared/",
        "/Shared",
        "/Shared/fluid",
        "/Workspace/Shared/fluid/garden alerts",
    ],
)
def test_a_folder_in_shared_is_refused_before_any_call(folder):
    api = FakeApi()
    with pytest.raises(CLIError) as ei:
        ensure(api, folder=folder)
    assert ei.value.exit_code == 2 and ei.value.event == UNSAFE
    assert "every workspace user holds CAN_MANAGE" in ei.value.context["why"]
    assert "only the identity that runs fluid test can edit" in ei.value.context["fix"]
    assert "/Workspace/Users/<ci identity>/" in ei.value.context["fix"]
    assert api.calls == []


def test_the_shared_folder_refusal_does_not_suggest_taking_edit_away():
    from fluid_build import _error_catalog

    with pytest.raises(CLIError) as ei:
        alert.parse_alert_folder("/Workspace/Shared/x")
    text = " ".join(_error_catalog.suggestions_for(ei.value.event))
    assert "CAN_EDIT" not in text and "away from" not in text


@pytest.mark.parametrize(
    "folder", ["/Workspace/SharedStuff/x", "/Users/ci@example.org/Shared", "/Workspace/shared/x"]
)
def test_a_folder_only_named_like_shared_passes_the_path_check(folder):
    assert alert.parse_alert_folder(folder) == folder


@pytest.mark.parametrize(
    "name, level",
    [
        ("users", "CAN_MANAGE"),
        ("users", "CAN_EDIT"),
        ("account users", "CAN_MANAGE"),
        ("account users", "CAN_EDIT"),
    ],
)
def test_a_folder_every_user_can_edit_is_refused_and_no_alert_is_made(name, level):
    api = FakeApi(acl=acl_of(group(name, level)))
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == UNSAFE
    assert ei.value.context["group"] == name and ei.value.context["level"] == level
    assert f"every workspace user holds {level} on {FOLDER} (the {name} group)" in (
        ei.value.context["why"]
    )
    assert ("POST", alert.ALERTS_PATH) not in api.verbs()


def test_a_level_set_on_the_folder_itself_counts_too():
    api = FakeApi(acl=acl_of(group("users", "CAN_EDIT", inherited=False)))
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.event == UNSAFE and ei.value.context["level"] == "CAN_EDIT"


@pytest.mark.parametrize("query", [None, "SELECT 1 AS failed"])
def test_an_alert_already_in_an_open_folder_is_refused_and_left_as_it_is(query):
    current = stored() if query is None else stored(query_text=query)
    api = FakeApi(pages=[[current]], acl=acl_of(group("users", "CAN_MANAGE")))
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.event == UNSAFE
    assert {v[0] for v in api.verbs()} == {"GET"}


@pytest.mark.parametrize(
    "acl",
    [acl_of(group("users", "CAN_EDIT")), {"access_control_list": []}],
    ids=["open", "unclear"],
)
def test_a_refusal_over_an_alert_already_there_says_to_trash_it(acl):
    api = FakeApi(pages=[[stored()]], acl=acl)
    with pytest.raises(CLIError) as ei:
        ensure(api)
    context = ei.value.context
    assert context["alert"] == f"{FOLDER}/{NAME}"
    assert f"move the alert already there ({FOLDER}/{NAME}) to the trash" in context["fix"]


def test_a_refusal_over_an_earlier_alert_names_the_alert_that_is_there_not_the_new_name():
    # An alert an earlier release made is not renamed while its folder is open to everyone, and the
    # refusal points at the alert that runs, by the name it holds.
    api = FakeApi(pages=[[earlier()]], acl=acl_of(group("users", "CAN_EDIT")))
    with pytest.raises(CLIError) as ei:
        ensure(api)
    context = ei.value.context
    assert context["alert"] == f"{FOLDER}/{EARLIER}"
    assert f"move the alert already there ({FOLDER}/{EARLIER}) to the trash" in context["fix"]
    assert {v[0] for v in api.verbs()} == {"GET"}  # nothing was renamed


def test_a_refusal_with_no_alert_there_names_none():
    api = FakeApi(acl=acl_of(group("users", "CAN_EDIT")))
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert "alert" not in ei.value.context and "trash" not in ei.value.context["fix"]


def test_what_the_service_says_never_carries_the_owner_address():
    """A level the service names oddly is quoted in the refusal, with the address taken out."""
    api = FakeApi(acl=acl_of(group("users", OWNER.upper())))
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert OWNER not in str(ei.value.context).lower()
    assert "metadata.owner.email" in ei.value.context["why"]


@pytest.mark.parametrize("level", ["CAN_READ", "CAN_RUN"])
def test_every_user_may_see_the_alert_and_a_note_says_so(level, capsys):
    api = FakeApi(acl=acl_of(group("users", level)))
    assert ensure(api)["action"] == "created"
    err = capsys.readouterr().err
    assert f"every workspace user holds {level} on {FOLDER} (the users group)" in err


@pytest.mark.parametrize(
    "acl",
    [
        None,
        {},
        {"access_control_list": []},
        acl_of({"group_name": "users"}),
        acl_of(group("users", "CAN_OWN")),
    ],
)
def test_folder_permissions_of_another_shape_are_refused(acl):
    """An answer that does not say plainly what every user holds could hide a grant."""
    api = FakeApi(acl=acl)
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == UNSAFE
    assert "so whether every workspace user can edit it is unknown" in ei.value.context["why"]
    assert ("POST", alert.ALERTS_PATH) not in api.verbs()


@pytest.mark.parametrize(
    "status",
    [
        {"object_type": "NOTEBOOK", "object_id": 7},
        {"object_type": "DIRECTORY"},
        {"object_type": "DIRECTORY", "object_id": ""},
        {},
    ],
)
def test_a_path_that_is_no_folder_or_has_no_id_is_refused(status):
    api = FakeApi(status=status)
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == UNSAFE
    assert ("POST", alert.ALERTS_PATH) not in api.verbs()
    assert not any("None" in call[1] for call in api.calls)


@pytest.mark.parametrize("failing", [("GET", ACL_PATH), ("GET", "/api/2.0/workspace/get-status")])
def test_permissions_this_identity_cannot_read_are_refused_with_what_to_do(failing):
    api = FakeApi(fail={failing: Denied(f"PERMISSION_DENIED: {OWNER} may not read this")})
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == UNSAFE
    context = ei.value.context
    assert "could not read who may change the folder" in context["why"]
    assert OWNER not in str(context)
    assert "CAN_MANAGE" in context["fix"] and "/Workspace/Users/<ci identity>/" in context["fix"]
    assert ("POST", alert.ALERTS_PATH) not in api.verbs()


def test_a_missing_folder_under_one_every_user_can_edit_is_refused_before_it_is_made():
    api = FakeApi(acl=acl_of(group("users", "CAN_EDIT")), missing={BARE})
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == UNSAFE
    context = ei.value.context
    assert context["results_alert"] == FOLDER and context["level"] == "CAN_EDIT"
    assert "/Workspace/Users/ci@example.org" in context["why"] and "inherit" in context["why"]
    assert ("POST", alert.MKDIRS_PATH) not in api.verbs()
    assert ("POST", alert.ALERTS_PATH) not in api.verbs()


def test_a_missing_folder_under_a_safe_one_is_made_as_before():
    api = FakeApi(missing={BARE + "/deeper", BARE + "/deeper/still"})
    assert ensure(api, folder=FOLDER + "/deeper/still")["action"] == "created"
    verbs = api.verbs()
    assert verbs.index(("GET", ACL_PATH)) < verbs.index(("POST", alert.MKDIRS_PATH))
    made = [c[3] for c in api.calls if c[1] == alert.MKDIRS_PATH]
    assert made == [{"path": BARE + "/deeper/still"}]


class _ParentUnreadable(FakeApi):
    """The first permissions read, the nearest existing parent's, is refused; the folder this
    identity makes after that is readable."""

    def do(self, method, path, query=None, body=None, **kw):
        if (method, path) == ("GET", ACL_PATH) and ("GET", ACL_PATH) not in self.verbs():
            self.calls.append((method, path, query, body))
            raise Denied("PERMISSION_DENIED: may not read the parent's permissions")
        return super().do(method, path, query=query, body=body, **kw)


def test_a_parent_this_identity_cannot_read_does_not_stop_the_folder_being_made():
    # Reading a folder's permissions is for its managers; an identity that may create a folder
    # need not manage its parent, and the check after the folder is made reads its own.
    api = _ParentUnreadable(missing={BARE})
    assert ensure(api)["action"] == "created"
    verbs = api.verbs()
    assert verbs.count(("GET", ACL_PATH)) == 2
    assert verbs.index(("POST", alert.MKDIRS_PATH)) < verbs.index(("POST", alert.ALERTS_PATH))


def test_a_folder_made_under_an_unreadable_parent_is_still_refused_when_it_is_unsafe():
    api = _ParentUnreadable(acl=acl_of(group("users", "CAN_EDIT")), missing={BARE})
    with pytest.raises(CLIError) as ei:
        ensure(api)
    assert ei.value.exit_code == 1 and ei.value.event == UNSAFE
    assert ("POST", alert.MKDIRS_PATH) in api.verbs()
    assert ("POST", alert.ALERTS_PATH) not in api.verbs()


# ------------------------------------------------- the real SDK, the stand-in


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """The Databricks stand-in, reached through the real SDK with a token."""
    pytest.importorskip("databricks.sdk")
    from tests.iac._fake_databricks import FakeDatabricks

    fake = FakeDatabricks().start()
    try:
        for name in ("DATABRICKS_CONFIG_PROFILE", "DATABRICKS_AUTH_TYPE", "DATABRICKS_CLIENT_ID"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("DATABRICKS_HOST", fake.endpoint)
        monkeypatch.setenv("DATABRICKS_TOKEN", FAKE_TOKEN)
        yield fake
    finally:
        fake.stop()


def test_the_real_sdk_creates_keeps_and_updates_the_alert(stand_in):
    fake = stand_in

    def run(contract=CONTRACT, warehouse="wh-1"):
        return alert.ensure_alert(
            FOLDER + "/", TABLE, contract, product_id=PRODUCT, warehouse_id=warehouse
        )

    assert run()["action"] == "created"
    assert BARE in fake.workspace_dirs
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


def test_the_real_sdk_renames_an_earlier_alert_in_place(stand_in):
    # What a workspace does with the rename: the alert keeps its id, and there is one of it.
    fake = stand_in

    def run():
        return alert.ensure_alert(FOLDER, TABLE, CONTRACT, product_id=PRODUCT, warehouse_id="wh")

    assert run()["action"] == "created"
    [alert_id] = fake.alerts
    fake.alerts[alert_id]["display_name"] = EARLIER
    fake.alerts[alert_id]["query_text"] = alert.alert_query(("main", "dq", "old_results"), PRODUCT)

    assert run()["action"] == "updated"
    assert list(fake.alerts) == [alert_id]
    assert fake.alerts[alert_id]["display_name"] == NAME
    assert fake.alerts[alert_id]["query_text"] == alert.alert_query(TABLE, PRODUCT)
    assert run()["action"] == "unchanged" and len(fake.alerts) == 1


@pytest.mark.parametrize(
    "folder, granted_on, level",
    [
        # every user may edit the folder itself
        ("/Users/ci@example.org/team alerts", "/Users/ci@example.org/team alerts", "CAN_EDIT"),
        # or a folder above it, whose permissions it inherits
        ("/fluid/garden/alerts", "/fluid", "CAN_MANAGE"),
    ],
)
def test_the_real_sdk_refuses_a_folder_every_user_can_change(stand_in, folder, granted_on, level):
    fake = stand_in
    fake.folder_acl[granted_on] = {("group_name", "users"): level}
    with pytest.raises(CLIError) as ei:
        alert.ensure_alert(
            "/Workspace" + folder, TABLE, CONTRACT, product_id=PRODUCT, warehouse_id="wh-1"
        )
    assert ei.value.event == UNSAFE and ei.value.context["level"] == level
    assert fake.alerts == {}


def test_the_real_sdk_does_not_make_a_folder_under_one_every_user_can_change(stand_in):
    fake = stand_in
    fake.workspace_dirs.add("/fluid")
    fake.folder_acl["/fluid"] = {("group_name", "users"): "CAN_MANAGE"}
    with pytest.raises(CLIError) as ei:
        alert.ensure_alert(
            "/Workspace/fluid/garden/alerts", TABLE, CONTRACT, product_id=PRODUCT, warehouse_id="w"
        )
    assert ei.value.event == UNSAFE and "/Workspace/fluid" in ei.value.context["why"]
    assert "/fluid/garden/alerts" not in fake.workspace_dirs and fake.alerts == {}


# ------------------------------------------------- the name carries the results table


def test_the_name_carries_the_results_table_and_two_tables_get_two_names():
    other = ("main", "dq", "results_b")
    assert alert.display_name(PRODUCT, TABLE) == NAME
    assert alert.display_name(PRODUCT, other) != NAME
    assert alert.display_name("library.holds", TABLE) != NAME


def test_two_spellings_of_one_results_table_are_one_alert():
    # Unity Catalog treats Main.DQ.Results and main.dq.results as one table.
    assert alert.display_name(PRODUCT, ("Main", "DQ", "Results")) == NAME
    api = Workspace()
    ensure(api, table=TABLE)
    ensure(api, table=("Main", "DQ", "Results"))
    assert api.names() == [NAME]


def test_an_alert_an_earlier_release_made_is_renamed_in_place_not_left_beside_a_new_one(capsys):
    api = Workspace(earlier())
    result = ensure(api)
    assert result["action"] == "updated" and result["alert_id"] == "a-1"
    assert api.names() == [NAME]  # one alert, the one that was there
    assert not [c for c in api.calls if c[0] == "POST"]
    _m, path, query, body = patch_call(api)
    assert path == f"{alert.ALERTS_PATH}/a-1" and query == {"update_mask": "display_name"}
    assert body == {"display_name": NAME}
    err = capsys.readouterr().err
    assert f"Alert updated: {FOLDER}/{NAME} (replaced: name;" in err
    assert f"an earlier forge-cli made it as {EARLIER!r}: renamed in place" in err
    # The next run finds it by its new name and changes nothing.
    assert ensure(api)["action"] == "unchanged" and api.names() == [NAME]


def test_the_adopted_alert_is_pointed_at_the_results_table_it_is_given():
    old_table = ("main", "dq", "results_a")
    api = Workspace(earlier(table=old_table))
    new_table = ("main", "dq", "results_b")
    result = ensure(api, table=new_table)
    assert result["action"] == "updated"
    [only] = api.alerts
    assert only["display_name"] == alert.display_name(PRODUCT, new_table)
    assert only["query_text"] == alert.alert_query(new_table, PRODUCT)
    # The summary names the results table too, so it moves with the query.
    mask = set(patch_call(api)[2]["update_mask"].split(","))
    assert mask == {"display_name", "query_text", "custom_summary"}


def test_two_deployments_with_two_results_tables_each_get_their_own_alert():
    api = Workspace()
    first, second = ("main", "team_a", "results"), ("main", "team_b", "results")
    assert ensure(api, table=first)["action"] == "created"
    assert ensure(api, table=second)["action"] == "created"
    assert api.names() == sorted(alert.display_name(PRODUCT, t) for t in (first, second))
    assert ensure(api, table=first)["action"] == "unchanged"
    assert ensure(api, table=second)["action"] == "unchanged" and len(api.alerts) == 2


def test_an_old_alert_beside_the_new_one_is_left_and_named_so_it_can_be_trashed(capsys):
    api = Workspace(stored(), earlier(alert_id="a-2"))
    result = ensure(api)
    assert result["action"] == "unchanged" and not [c for c in api.calls if c[0] == "PATCH"]
    assert api.names() == sorted([NAME, EARLIER])  # nothing was changed or deleted
    err = capsys.readouterr().err
    assert f"Note: an alert named {EARLIER!r} is also in {FOLDER}" in err
    assert "move it to the trash" in err


def test_two_old_alerts_are_not_guessed_between():
    api = Workspace(earlier(alert_id="a-1"), earlier(alert_id="a-2"))
    with pytest.raises(CLIError) as refused:
        ensure(api)
    assert refused.value.event == "test_results_alert_duplicate"
    assert refused.value.context["results_alert"] == f"{FOLDER}/{EARLIER}"  # the alerts it is about
    assert refused.value.context["alerts"] == 2
    assert not [c for c in api.calls if c[0] in ("POST", "PATCH")]


def test_two_old_alerts_beside_the_new_one_are_counted_in_the_note(capsys):
    api = Workspace(stored(), earlier(alert_id="a-2"), earlier(alert_id="a-3"))
    assert ensure(api)["action"] == "unchanged"
    assert not [c for c in api.calls if c[0] in ("POST", "PATCH")]
    assert f"Note: 2 alerts named {EARLIER!r} are also in {FOLDER}" in capsys.readouterr().err


def test_an_old_alert_in_another_folder_is_not_touched():
    api = Workspace(earlier(parent_path="/Workspace/Users/other@example.org/alerts"))
    assert ensure(api)["action"] == "created"
    assert len(api.alerts) == 2
