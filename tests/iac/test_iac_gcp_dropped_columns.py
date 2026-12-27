# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column that is gone from a BigQuery contract: its data is deleted, so the gate stops.

terraform-provider-google plans it as an update in place and runs ``ALTER TABLE ... DROP
COLUMN``. The first tests read plans written here; the last run the whole ``fluid apply`` with
the real ``tofu`` against ``_fake_bigquery.FakeBigQuery``, skipped unless ``tofu`` is on PATH.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build._contract_loader import CLIError
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.providers.gcp_columns import dropped_columns

from .test_iac_aws_apply_engine_moto import _apply_args, _write_plan
from .test_iac_gcp_decimal_parameters_plan import _contract
from .test_iac_gcp_governance_plan import (  # noqa: F401 - fake and tofu_env are fixtures
    PROJECT,
    _row_filtered,
    fake,
    tofu_env,
)

_LOG = logging.getLogger("test")
ADDRESS = "google_bigquery_table.garden_orders"


def _schema(*columns: Any) -> str:
    """A name is a string column, ``(name, [names])`` a record."""
    return json.dumps(
        [
            (
                {"name": c, "type": "STRING"}
                if isinstance(c, str)
                else {"name": c[0], "type": "RECORD", "fields": json.loads(_schema(*c[1]))}
            )
            for c in columns
        ]
    )


def _update(live: Any, planned: Any, actions: Any = ("update",), **values: Any) -> Dict[str, Any]:
    place = {"project": "garden", "dataset_id": "sales", "table_id": "orders", **values}
    return {
        "resource_changes": [
            {
                "address": ADDRESS,
                "type": "google_bigquery_table",
                "change": {
                    "actions": list(actions),
                    "before": {**place, "schema": live},
                    "after": {**place, "schema": planned},
                },
            }
        ]
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "live, planned, gone",
    [
        (["id", "note"], ["id"], "note"),
        (["id", "note", "due"], ["id"], "note, due"),
        (["id", "note"], ["id", "remark"], "note"),
        (["id", ("fee", ["net", "tax"])], ["id", ("fee", ["net"])], "fee.tax"),
        (["id", ("fee", ["net", "tax"])], ["id"], "fee"),
        (["id"], ["id", "note"], ""),
        (["id", "note"], ["note", "id"], ""),
    ],
    ids=["one", "two", "renamed", "nested", "a record", "added", "another order"],
)
def test_each_column_that_goes_is_named(live, planned, gone):
    lines = dropped_columns(_update(_schema(*live), _schema(*planned)), {})
    said = f"garden.sales.orders: column(s) {gone} dropped, with their values in every row"
    assert lines == ([said] if gone else [])


@pytest.mark.unit
def test_columns_the_plan_hides_are_read_from_the_module():
    """While a policy tag is new the plan shows no columns: an apply that adds one must not
    stop, and one that drops a column as well must."""
    tables = {"garden_orders": {"schema": _schema("id", "note")}}
    assert dropped_columns(_update(_schema("id", "note"), None), tables) == []
    (line,) = dropped_columns(_update(_schema("id", "note", "due"), None), tables)
    assert "column(s) due dropped" in line


@pytest.mark.unit
@pytest.mark.parametrize("live, planned", [(_schema("id"), None), ("[", "[]"), ("{}", "[]")])
def test_columns_that_are_not_shown_count(live, planned):
    (line,) = dropped_columns(_update(live, planned), {})
    assert "a drop cannot be ruled out" in line


@pytest.mark.unit
def test_a_table_without_columns_does_not_count():
    """A contract need not name any, and a table without them has nothing to lose."""
    for live in (None, "", "null", "[]"):
        assert dropped_columns(_update(live, _schema("id")), {}) == []
    unnamed: Dict[str, Any] = {"garden_orders": {"table_id": "orders"}}
    for planned in (None, "null", _schema("id", "note")):
        assert dropped_columns(_update(_schema("id", "note"), planned), unnamed) == []


@pytest.mark.unit
def test_the_review_reads_the_contract_for_columns_the_plan_hides():
    """Through the engine and the plugin, with a policy tag in the contract."""
    contract = _contract(COLUMNS)
    expose = contract["exposes"][0]
    ours, theirs = "group:a@company.example", "group:b@company.example"
    restriction = {"principal": theirs, "columns": ["note"], "access": "deny"}
    expose["policy"] = {"authz": {"readers": [ours], "columnRestrictions": [restriction]}}
    expose["binding"]["principals"] = {ours: "group:a@garden.dev", theirs: "group:b@garden.dev"}
    contract["accessPolicy"] = {"grants": [{"principal": ours, "permissions": ["read"]}]}
    plugin = get_iac_plugin("gcp")
    ((name, table),) = plugin.emit(contract)["google_bigquery_table"].items()
    assert "policyTags" in table["schema"]

    def said(*live: Any) -> List[str]:
        plan = _update(_schema(*live), None)
        plan["resource_changes"][0]["address"] = f"google_bigquery_table.{name}"
        changes = {"add": 0, "change": 1, "remove": 0}
        return engine._in_place_changes(plugin, changes, "x", {}, plan, contract=contract)

    record = ("fee", ["net", "tax"])
    assert said("id", "note", record) == []
    (line,) = said("id", "note", record, "due")
    assert "column(s) due dropped" in line


@pytest.mark.unit
def test_what_holds_no_rows_or_is_not_updated_does_not_count():
    live, planned = _schema("id", "note"), _schema("id")
    assert dropped_columns(_update(live, planned, view=[{"query": "SELECT 1"}]), {}) == []
    for actions in (["no-op"], ["create"], ["delete", "create"], ["delete"]):
        assert dropped_columns(_update(live, planned, actions), {}) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "recorded, gone",
    [
        (["id"], ""),
        (["id", "note"], "note"),
        (None, "note, extra"),
        (["id", "note", "extra"], "note, extra"),
    ],
    ids=["both are the build's", "one was there", "nothing changed", "both were there"],
)
def test_after_a_build_only_what_the_state_held_counts(recorded, gone, caplog):
    plan = _update(_schema("id", "note", "extra"), _schema("id"))
    if recorded:
        drift = _update(_schema(*recorded), _schema("id", "note", "extra"))
        plan["resource_drift"] = drift["resource_changes"]
    lines = dropped_columns(plan, {}, after_build=True)
    assert [f"column(s) {gone} dropped" in line for line in lines] == ([True] if gone else [])
    others = [name for name in ("note", "extra") if name not in gone]
    said = " ".join(record.getMessage() for record in caplog.records)
    assert ("are dropped again" in said) is bool(others)
    assert all(name in said for name in others)
    always = dropped_columns(plan, {})
    counted = [name for name in ("note", "extra") if any(f" {name}" in line for line in always)]
    assert counted == ["note", "extra"], "an apply of its own counts both"
    by_a_build = [line for line in always if "a build may have written them" in line]
    assert [name for name in others if name in "".join(by_a_build)] == others


# ── the whole ``fluid apply`` ────────────────────────────────────────────

real_tofu = [
    pytest.mark.integration,
    pytest.mark.gcp,
    pytest.mark.provider,
    pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH"),
]


#: Everything but loopback and the OpenTofu registry goes to a closed port, so nothing here can
#: reach Google, whatever the provider makes of the endpoint.
CLOSED_ROUTES = {
    "HTTPS_PROXY": "http://127.0.0.1:9",
    "HTTP_PROXY": "http://127.0.0.1:9",
    "NO_PROXY": "127.0.0.1,localhost,.opentofu.org,.github.com,.githubusercontent.com",
}


@pytest.fixture
def only_the_stand_in(monkeypatch, fake, tofu_env):  # noqa: F811
    """An environment in which ``fluid apply`` finds the stand-in and nothing else."""
    for name in [n for n in os.environ if n.startswith(("GOOGLE_", "CLOUDSDK_", "GCLOUD_"))]:
        monkeypatch.delenv(name)
    for name, value in {
        **CLOSED_ROUTES,
        "CLOUDSDK_CONFIG": tofu_env["CLOUDSDK_CONFIG"],
        "GOOGLE_BIG_QUERY_CUSTOM_ENDPOINT": fake.endpoint,
        "GOOGLE_OAUTH_ACCESS_TOKEN": "fake-token",  # pragma: allowlist secret
        "GOOGLE_PROJECT": PROJECT,
    }.items():
        monkeypatch.setenv(name, value)
    return fake


def fluid_apply(tmp_path: Path, contract: Dict[str, Any], **over: Any) -> int:
    plan = _write_plan(tmp_path / "contract.json", contract)
    args = _apply_args(plan, tmp_path, **{"provider": "gcp", **over})
    return engine.apply_via_opentofu(args, _LOG)


COLUMNS: List[Dict[str, Any]] = [
    {"name": "id", "type": "string", "required": True},
    {"name": "note", "type": "string"},
    {
        "name": "fee",
        "type": "struct",
        "fields": [{"name": "net", "type": "string"}, {"name": "tax", "type": "string"}],
    },
]


def _names(fake: Any) -> List[str]:  # noqa: F811
    return [f["name"] for f in fake.tables[(PROJECT, "sales", "orders")]["schema"]["fields"]]


class TestTheWholeApply:
    pytestmark = real_tofu

    def test_it_stops_before_a_column_is_dropped_and_the_flag_lets_it_on(
        self, tmp_path, only_the_stand_in, capfd
    ):
        fake = only_the_stand_in  # noqa: F811
        assert fluid_apply(tmp_path, _contract(COLUMNS)) == 0
        without = _contract([COLUMNS[0], COLUMNS[2]])
        capfd.readouterr()

        with pytest.raises(CLIError) as raised:
            fluid_apply(tmp_path, without)
        assert "+0 ~1 -0" in capfd.readouterr().out, "no removal in the plan's summary"
        assert raised.value.event == "opentofu_data_loss_gate"
        assert "sales.orders: column(s) note dropped" in str(raised.value.context)
        assert fake.queries == [] and _names(fake) == ["id", "note", "fee"]

        assert fluid_apply(tmp_path, without, allow_data_loss=True) == 0
        assert len(fake.queries) == 1 and "DROP COLUMN `note`" in fake.queries[0]
        assert _names(fake) == ["id", "fee"]

    @pytest.mark.parametrize("change", ["renamed", "nested", "another case"])
    def test_what_the_provider_replaces_the_table_for_stops_too(
        self, change, tmp_path, only_the_stand_in
    ):
        fake = only_the_stand_in  # noqa: F811
        assert fluid_apply(tmp_path, _contract(COLUMNS)) == 0
        columns = copy.deepcopy(COLUMNS)
        if change == "nested":
            del columns[2]["fields"][1]
        else:
            columns[1]["name"] = {"renamed": "remark", "another case": "Note"}[change]
        with pytest.raises(CLIError) as raised:
            fluid_apply(tmp_path, _contract(columns))
        assert raised.value.event == "opentofu_data_loss_gate"
        assert _names(fake) == ["id", "note", "fee"]

    def test_a_new_column_does_not_stop(self, tmp_path, only_the_stand_in):
        fake = only_the_stand_in  # noqa: F811
        assert fluid_apply(tmp_path, _contract(COLUMNS)) == 0
        more = [*COLUMNS, {"name": "due", "type": "date"}]
        assert fluid_apply(tmp_path, _contract(more)) == 0
        assert _names(fake) == ["id", "note", "fee", "due"]

    def _rebuilt(self, fake: Any, *more: str) -> None:  # noqa: F811
        """The table as a dbt build leaves it: no policies, the columns of its SELECT."""
        key = (PROJECT, "sales", "orders")
        fake.row_policies.pop(key)
        fields = fake.tables[key]["schema"]["fields"]
        fields.extend({"name": name, "type": "STRING", "mode": "NULLABLE"} for name in more)

    def _again(self, tmp_path: Path, contract: Dict[str, Any]) -> int:
        args = _apply_args(tmp_path / "contract.json", tmp_path, provider="gcp")
        return engine.apply_again_after_build(args, _LOG, contract, lambda losses: losses)

    def test_a_column_of_the_build_does_not_keep_the_policies_away(
        self, tmp_path, only_the_stand_in
    ):
        """The apply after a dbt build runs with the gate on. Were it stopped for a column the
        model writes and the contract does not name, the table would stand without its row
        access policies."""
        fake, contract = only_the_stand_in, _row_filtered()  # noqa: F811
        assert fluid_apply(tmp_path, contract) == 0
        policies = copy.deepcopy(fake.row_policies)
        assert policies
        self._rebuilt(fake, "of_the_model")
        assert self._again(tmp_path, contract) == 0
        assert set(fake.row_policies) == set(policies)

    def test_a_column_the_state_held_still_stops_after_a_build(self, tmp_path, only_the_stand_in):
        fake, contract = only_the_stand_in, _row_filtered()  # noqa: F811
        contract["exposes"][0]["contract"]["schema"].append({"name": "note", "type": "string"})
        assert fluid_apply(tmp_path, contract) == 0
        self._rebuilt(fake, "of_the_model")
        del contract["exposes"][0]["contract"]["schema"][-1]
        with pytest.raises(CLIError) as raised:
            self._again(tmp_path, contract)
        assert raised.value.event == "apply_governance_after_build_refused"
        assert "column(s) note dropped" in str(raised.value.context)
        assert fake.queries == []

    def test_a_table_without_columns_can_be_changed(self, tmp_path, only_the_stand_in, capfd):
        """The contract names none, and the plan shows none: nothing can be dropped."""
        fake = only_the_stand_in  # noqa: F811
        unnamed = _contract([])
        assert fluid_apply(tmp_path, unnamed) == 0
        capfd.readouterr()
        unnamed["metadata"] = {"layer": "gold"}
        unnamed["exposes"][0]["description"] = "Orders of the garden shop"
        unnamed["exposes"][0]["binding"]["location"]["partitionBy"] = []
        unnamed["exposes"][0]["lifecycle"] = {}
        unnamed["domain"] = "garden"
        assert fluid_apply(tmp_path, unnamed) == 0
        # The dataset changes with the table.
        assert "+0 ~2 -0" in capfd.readouterr().out and fake.queries == []

    def test_a_column_that_a_build_left_stops_the_next_apply_and_says_so(
        self, tmp_path, only_the_stand_in
    ):
        """A table without policies whose partitions do not expire has no second apply, so the
        column is still there."""
        fake = only_the_stand_in  # noqa: F811
        assert fluid_apply(tmp_path, _contract(COLUMNS)) == 0
        extra = {"name": "of_the_model", "type": "STRING", "mode": "NULLABLE"}
        fake.tables[(PROJECT, "sales", "orders")]["schema"]["fields"].append(extra)
        for _run in range(2):
            with pytest.raises(CLIError) as raised:
                fluid_apply(tmp_path, _contract(COLUMNS))
            said = str(raised.value.context)
            assert "column(s) of_the_model dropped" in said and "a build may have written" in said
            assert "name them in the contract" in said and "the model's SQL" in said
        named = [*COLUMNS, {"name": "of_the_model", "type": "string"}]
        assert fluid_apply(tmp_path, _contract(named)) == 0
        assert fake.queries == [] and "of_the_model" in _names(fake)

    def test_a_table_whose_partitions_expire_gets_its_expiry_back(
        self, tmp_path, only_the_stand_in, caplog
    ):
        """It has a second apply without any policy. The build's column goes with a warning, so
        the next apply does not stop for it."""
        fake = only_the_stand_in  # noqa: F811
        contract = _contract([*COLUMNS, {"name": "day", "type": "date"}])
        contract["exposes"][0]["binding"]["location"]["partitionBy"] = ["day"]
        contract["exposes"][0]["lifecycle"] = {"retention": "P30D", "expire": True}
        assert fluid_apply(tmp_path, contract) == 0
        table = fake.tables[(PROJECT, "sales", "orders")]
        expiry = table["timePartitioning"].pop("expirationMs")
        extra = {"name": "of_the_model", "type": "STRING", "mode": "NULLABLE"}
        table["schema"]["fields"].append(extra)

        args = _apply_args(tmp_path / "contract.json", tmp_path, provider="gcp")
        assert engine._expiry_after_dbt(args, _LOG, contract) == 0
        table = fake.tables[(PROJECT, "sales", "orders")]
        assert table["timePartitioning"]["expirationMs"] == expiry
        assert "of_the_model" not in _names(fake) and len(fake.queries) == 1
        assert "of_the_model, added since the first apply, are dropped again" in caplog.text
        assert fluid_apply(tmp_path, contract) == 0
