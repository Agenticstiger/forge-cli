# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An owner alert someone moved to the workspace trash, Stage 1: what the apply reads and drops.

``databricks_alerts.trashed_in_state`` reads each alert of the state from the stand-in
workspace (``_fake_databricks.py`` serves a trashed alert with ``lifecycle_state`` DELETED, as
a live workspace does), and the engine's ``_drop_trashed`` forgets those addresses before the
plan; a dry run only says so. No ``tofu``: ``test_iac_databricks_alerts_fake_e2e.py`` runs the
same through the real ``fluid`` CLI, ``tofu`` and the provider.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import IAC_PLUGINS, data_dir, runner
from fluid_build.iac.providers import databricks_alerts as alerts

from ._fake_databricks import FakeDatabricks

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

OWNER = "curator@library.example.org"
LOANS = "databricks_alert_v2.library_loans_main_circulation_loans"
HOLDS = "databricks_alert_v2.library_loans_main_circulation_holds"
PLUGIN = IAC_PLUGINS["databricks"]


@pytest.fixture
def fake() -> Iterator[FakeDatabricks]:
    server = FakeDatabricks().start()
    try:
        yield server
    finally:
        server.stop()


def _alert(fake: FakeDatabricks, table: str = "loans") -> str:
    """Create the owner alert of ``table`` as the provider would; its id."""
    owner_alert = alerts.OwnerAlert(
        "library.loans", table, "main", "circulation", table, "status", OWNER
    )
    body = owner_alert.body("wh-0123456789abcdef")
    return fake.client().api_client.do("POST", "/api/2.0/alerts", body=body)["id"]


def _state(*entries: Tuple[str, str], mode: str = "managed") -> List[Dict[str, Any]]:
    """Alerts as ``tofu show -json`` lists a state's resources."""
    subscriptions = [{"user_email": OWNER}]
    return [
        {
            "address": address,
            "mode": mode,
            "type": alerts.RESOURCE_TYPE,
            "name": address.rsplit(".", 1)[-1],
            "values": {
                "id": alert_id,
                "evaluation": {"notification": {"subscriptions": subscriptions}},
            },
        }
        for address, alert_id in entries
    ]


def _check(state: List[Dict[str, Any]], client_factory: Any) -> Tuple[List[str], List[str]]:
    said: List[str] = []
    return alerts.trashed_in_state(state, said.append, client_factory), said


def _never() -> Any:
    raise AssertionError("no client is needed")


class TestTheCheck:
    def test_a_trashed_alert_is_named_and_a_live_one_is_not(self, fake):
        loans, holds = _alert(fake), _alert(fake, "holds")
        fake.trash_alert(loans)

        trashed, said = _check(_state((LOANS, loans), (HOLDS, holds)), fake.client)
        assert (trashed, said) == ([LOANS], [])

    def test_the_plugin_answers_through_it(self, fake):
        loans = _alert(fake)
        fake.trash_alert(loans)
        said: List[str] = []
        assert PLUGIN.trashed_in_state(_state((LOANS, loans)), said.append, fake.client) == [LOANS]

    def test_one_deleted_for_good_is_left_to_the_provider(self, fake):
        loans = _alert(fake)
        fake.client().api_client.do("DELETE", f"/api/2.0/alerts/{loans}", query={"purge": "true"})

        # Its refresh answers a 404 by dropping it from the state.
        assert _check(_state((LOANS, loans)), fake.client) == ([], [])

    def test_a_failed_read_is_a_note_with_no_owner_and_no_token(self, fake, monkeypatch):
        monkeypatch.setenv("DATABRICKS_TOKEN", "fake-token-0123456789-for-the-scrub")
        loans = _alert(fake)
        fake.trash_alert(loans)
        fake.fail_route(
            "GET",
            r"/api/2\.0/alerts/",
            status=500,
            message=f"backend error for {OWNER} with fake-token-0123456789-for-the-scrub",
        )

        trashed, said = _check(_state((LOANS, loans)), fake.client)
        assert trashed == []
        (note,) = said
        assert note.startswith(f"  note: {LOANS} not checked for the trash: ")
        assert "backend error for <owner>" in note
        assert OWNER not in note and "fake-token-0123456789" not in note

    def test_a_state_without_alerts_builds_no_client(self):
        table = {
            "address": "databricks_sql_table.t",
            "mode": "managed",
            "type": "databricks_sql_table",
        }
        assert _check([table], _never) == ([], [])

    @pytest.mark.parametrize(
        "address",
        [
            "module.loans.databricks_alert_v2.loans",
            "databricks_alert_v2.loans[0]",
            'databricks_alert_v2.loans["a"]',
            "databricks_alert_v2.-lock=false",
        ],
    )
    def test_an_address_this_module_does_not_write_is_left_alone(self, address):
        assert _check(_state((address, "0f1e2d3c-0000-4000-8000-000000000001")), _never) == ([], [])

    def test_a_data_source_is_not_read(self):
        state = _state((LOANS, "0f1e2d3c-0000-4000-8000-000000000001"), mode="data")
        assert _check(state, _never) == ([], [])

    @pytest.mark.parametrize("alert_id", ["../jobs/1", "a/b", "x?purge=true", "", "%2e%2e", 7])
    def test_an_id_that_is_no_alert_id_is_never_sent(self, fake, alert_id):
        trashed, said = _check(_state((LOANS, alert_id)), fake.client)  # type: ignore[arg-type]
        assert trashed == [] and fake.requests == []
        assert said == [
            f"  note: {LOANS} not checked for the trash: its id in the state is not an alert id"
        ]

    def test_without_the_extra_each_alert_is_left_with_a_note(self):
        def missing() -> Any:
            raise ImportError("No module named 'databricks'")

        trashed, said = _check(_state((LOANS, "0f1e2d3c-0000-4000-8000-000000000001")), missing)
        assert trashed == []
        assert said == [
            f"  note: {LOANS} not checked for the trash: databricks-sdk is not installed "
            "(pip install 'data-product-forge[databricks]')"
        ]

    def test_a_client_that_cannot_be_built_is_a_note(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_TOKEN", "fake-token-0123456789-for-the-scrub")

        def refused() -> Any:
            raise ValueError("no workspace for fake-token-0123456789-for-the-scrub")

        trashed, said = _check(_state((LOANS, "0f1e2d3c-0000-4000-8000-000000000001")), refused)
        assert trashed == []
        (note,) = said
        assert note.startswith(f"  note: {LOANS} not checked for the trash: no workspace for ")
        assert "fake-token-0123456789" not in note


class TestTheHint:
    @pytest.mark.parametrize(
        "detail",
        [
            (
                "Cannot move node 'fluid library.loans: loans data quality-2026-11-30 00:00:00"
                + ".dbalert.json' (ID: 4100000000000) because it is in trash folder"
            ),
            "Alert 0f1e2d3c-0000-4000-8000-000000000001 is already trashed",
        ],
    )
    def test_an_alert_refused_in_the_trash_says_run_the_apply_again(self, detail):
        (hint,) = PLUGIN.apply_failure_hints(LOANS, detail)
        assert hint.startswith("The alert is in the workspace trash")
        assert "Run fluid apply again" in hint and "fluid plan --tofu again" in hint

    def test_any_other_refusal_keeps_the_workspace_user_hint(self):
        hints = PLUGIN.apply_failure_hints(LOANS, "User someone is not a member of this workspace")
        assert any("must be a user of this workspace" in hint for hint in hints)

    def test_a_delete_without_an_address_gets_the_trash_hint_from_its_detail(self):
        err = engine._apply_failure(_failed_delete(_ALREADY_TRASHED), "/wd", PLUGIN)
        assert any(
            hint.startswith("The alert is in the workspace trash") for hint in err.suggestions
        )

    @pytest.mark.parametrize(
        "detail",
        [
            "connection reset by peer",
            (
                "Cannot move node 'sales.lvdash.json' (ID: 4100000000000) because it is in trash "
                + "folder"
            ),
        ],
    )
    def test_a_delete_that_failed_otherwise_gets_no_alert_hint(self, detail):
        err = engine._apply_failure(_failed_delete(detail), "/wd", PLUGIN)
        assert not any("workspace trash" in hint for hint in err.suggestions)
        assert not any("must be a user of this workspace" in hint for hint in err.suggestions)


_ALREADY_TRASHED = "Alert 0f1e2d3c-0000-4000-8000-000000000001 is already trashed"


def _failed_delete(detail: str) -> runner.TofuResult:
    """A failed ``tofu apply -json``: the delete's diagnostic names no address (the provider
    puts it on the ``apply_errored`` hook event only)."""
    events = [
        {"type": "apply_errored", "hook": {"resource": {"addr": LOANS}, "action": "delete"}},
        {
            "type": "diagnostic",
            "diagnostic": {
                "severity": "error",
                "summary": "failed to delete alert_v2",
                "detail": detail,
            },
        },
    ]
    return runner.TofuResult("apply", 1, "", "", events=events)


#: What ``tofu state rm`` printed on stderr when the state file could not be written.
_LOCK_REFUSED = (
    "\x1b[31m\u2577\x1b[0m\x1b[0m\n\x1b[31m\u2502\x1b[0m \x1b[0m\x1b[1m\x1b[31mError: "
    "\x1b[0m\x1b[0m\x1b[1mError acquiring the state lock\x1b[0m\n\x1b[31m\u2502\x1b[0m "
    "\x1b[0m\n\x1b[31m\u2502\x1b[0m \x1b[0mError message: open terraform.tfstate: "
    "permission denied\n\x1b[31m\u2502\x1b[0m \x1b[0m\n\x1b[31m\u2502\x1b[0m \x1b[0m"
    "OpenTofu acquires a state lock to protect the state from being written\n"
    "\x1b[31m\u2502\x1b[0m \x1b[0mby multiple users at the same time. Please resolve the "
    "issue above and try\n\x1b[31m\u2502\x1b[0m \x1b[0magain. For most commands, you can "
    'disable locking with the "-lock=false"\n\x1b[31m\u2502\x1b[0m \x1b[0mflag, but this '
    "is not recommended.\n\x1b[31m\u2575\x1b[0m\x1b[0m\n"
)


class _Finder:
    def __init__(self, answer: List[str]) -> None:
        self.answer = answer
        self.states: List[Any] = []

    def trashed_in_state(self, state: Any, say: Any = None) -> List[str]:
        self.states.append(state)
        return list(self.answer)


def _engine(plugin: Any, declared: Tuple[str, ...] = (LOANS,)) -> engine._Engine:
    module = {"resource": {alerts.RESOURCE_TYPE: {a.split(".", 1)[1]: {} for a in declared}}}
    return engine._Engine(
        contract={},
        provider="databricks",
        plugin=plugin,
        target=SimpleNamespace(workdir=Path("/wd")),
        module_path=Path("/wd/main.tf.json"),
        module=json.dumps(module),
        actions=(),
        env={"TF_IN_AUTOMATION": "1"},
        report=None,
    )


class TestTheDrop:
    @pytest.fixture
    def tofu(self, monkeypatch) -> Dict[str, Any]:
        calls: Dict[str, Any] = {
            "read": 0,
            "state": _state((LOANS, "x"), (HOLDS, "y")),
            "rm": [],
            "rc": 0,
        }

        def read(workdir: str, *, env: Any) -> List[Dict[str, Any]]:
            calls["read"] += 1
            return calls["state"]

        def state_rm(workdir: str, addresses: List[str], *, env: Any) -> runner.TofuResult:
            calls["rm"].append((workdir, list(addresses)))
            return runner.TofuResult("state-rm", calls["rc"], "", _LOCK_REFUSED)

        monkeypatch.setattr(engine.runner, "tofu_state_resources", read)
        monkeypatch.setattr(engine.runner, "tofu_state_rm", state_rm)
        return calls

    def test_a_plugin_without_the_capability_reads_no_state(self, tofu):
        engine._drop_trashed(_engine(object()), logging.getLogger("t"), dry_run=False)
        assert tofu["read"] == 0 and tofu["rm"] == []

    def test_an_empty_state_asks_the_plugin_nothing(self, tofu):
        tofu["state"] = []
        finder = _Finder([LOANS])
        engine._drop_trashed(_engine(finder), logging.getLogger("t"), dry_run=False)
        assert finder.states == [] and tofu["rm"] == []

    def test_nothing_in_the_trash_changes_nothing(self, tofu, capfd):
        engine._drop_trashed(_engine(_Finder([])), logging.getLogger("t"), dry_run=False)
        assert tofu["rm"] == [] and capfd.readouterr().out == ""

    def test_the_apply_drops_what_is_in_the_trash_and_says_so(self, tofu, capfd, caplog):
        finder = _Finder([LOANS, HOLDS, LOANS])
        with caplog.at_level(logging.DEBUG, logger="t"):
            engine._drop_trashed(_engine(finder), logging.getLogger("t"), dry_run=False)

        assert finder.states == [tofu["state"]]
        assert tofu["rm"] == [("/wd", [LOANS, HOLDS])]
        out = " ".join(capfd.readouterr().out.split())  # Rich wraps at the terminal width
        assert (
            f"trashed: {LOANS} is in the trash: dropped from the state, so this plan creates it "
            "again"
        ) in out
        assert (
            f"trashed: {HOLDS} is in the trash: dropped from the state; the contract no longer "
            "asks for it"
        ) in out
        assert OWNER not in out
        (event,) = [r.getMessage() for r in caplog.records if "opentofu_trashed" in r.getMessage()]
        assert "opentofu_trashed_dropped_from_state" in event and LOANS in event

    def test_a_dry_run_writes_no_state_and_says_what_the_apply_will_drop(self, tofu, capfd):
        engine._drop_trashed(_engine(_Finder([LOANS, HOLDS])), logging.getLogger("t"), dry_run=True)

        assert tofu["rm"] == []
        out = " ".join(capfd.readouterr().out.split())  # Rich wraps at the terminal width
        assert (
            f"trashed: {LOANS} is in the trash: fluid apply drops it from the state and "
            "creates it again (a dry run writes no state, so this plan still counts it)"
        ) in out
        assert (
            f"{HOLDS} is in the trash: fluid apply drops it from the state instead of deleting it"
            in out
        )

    def test_an_address_the_state_does_not_hold_never_reaches_state_rm(self, tofu, capfd):
        finder = _Finder([LOANS, "-lock=false", "databricks_alert_v2.elsewhere"])
        engine._drop_trashed(_engine(finder), logging.getLogger("t"), dry_run=False)

        assert tofu["rm"] == [("/wd", [LOANS])]
        assert "lock=false" not in capfd.readouterr().out

    def test_a_state_that_cannot_be_changed_stops_the_run_with_the_command(self, tofu):
        tofu["rc"] = 1
        with pytest.raises(CLIError) as refused:
            engine._drop_trashed(_engine(_Finder([LOANS])), logging.getLogger("t"), dry_run=False)

        assert refused.value.event == "opentofu_trashed_not_dropped"
        error = refused.value.context["error"]
        assert error == (
            "what is in the trash could not be dropped from the state, so the plan would still "
            "count it: Error: Error acquiring the state lock Error message: open "
            "terraform.tfstate: permission denied"
        )
        assert "\x1b" not in error and "\u2502" not in error
        assert refused.value.suggestions[-1] == (
            f"Run {data_dir.hand_command('/wd', {'TF_IN_AUTOMATION': '1'})} state rm {LOANS}, then fluid apply again"
        )
        # The catalog names the way out; the command it points to is the last line.
        assert any("a role that may write the state" in s for s in refused.value.suggestions[:-1])
