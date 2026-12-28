# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The checks on a table forge only maintains: where it reads, whose it is before anything
governs it, what the state holds of it, and what the run says (``aws_maintained.py``,
``cli/_apply_maintained_tables.py``).
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.base import UnsupportedBindingError
from tests.iac.test_iac_aws_maintained import (  # noqa: F401 - _operator is a fixture
    ANALYST,
    BUCKET,
    CID,
    TABLE,
    _contract,
    _expose,
    _module,
    _operator,
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]

GRANTS = {"grants": [{"principal": ANALYST, "permissions": ["SELECT"]}]}
LOCATION = "s3://garden-lake/beds"


def _governed(**extra: Any) -> Dict[str, Any]:
    return _contract(_expose(governance={**GRANTS, **extra}))


def _addresses(module: Dict[str, Any]) -> Dict[str, Any]:
    return {part: {k: sorted(v) for k, v in module[part].items()} for part in ("resource", "data")}


class TestLocation:
    def test_the_lookup_checks_where_the_table_reads(self) -> None:
        lookup = _module(_contract())["data"]["aws_glue_catalog_table"][TABLE]

        nowhere, elsewhere = lookup["lifecycle"]["postcondition"]
        live = (
            'trimsuffix(replace(try(self.storage_descriptor[0].location, ""), "/^s3[an]:/", "s3:"),'
            ' "/")'
        )
        assert nowhere["condition"] == f'${{{live} != ""}}'
        # Holds for a table with no location too, so that only the first check fails there.
        assert elsewhere["condition"] == f'${{{live} == "" || {live} == "{LOCATION}"}}'
        assert "names no location" in nowhere["error_message"]
        assert "reads another location than the contract names" in elsewhere["error_message"]
        assert all(LOCATION in check["error_message"] for check in (nowhere, elsewhere))

    def test_a_region_moves_no_address_and_no_location(self) -> None:
        """The upgrade's first apply, with the region a sovereignty policy asks for."""
        plain, placed = _governed(), _governed()
        placed["exposes"][0]["binding"]["location"]["region"] = "eu-central-1"
        without, given = _module(plain), _module(placed)

        assert "eu-central-1" in str(given["provider"]) and "provider" not in without
        assert _addresses(given) == _addresses(without)
        assert given["removed"] == without["removed"] != []
        assert given["data"]["aws_glue_catalog_table"] == without["data"]["aws_glue_catalog_table"]
        assert given["data"]["aws_s3_bucket"] == without["data"]["aws_s3_bucket"]

    def test_contract_text_cannot_leave_the_string(self) -> None:
        expose = _expose()
        expose["binding"]["location"]["path"] = 'a"${file("x")}'
        lookup = _module(_contract(expose))["data"]["aws_glue_catalog_table"][TABLE]

        condition = lookup["lifecycle"]["postcondition"][1]["condition"]
        assert "file(" not in condition and condition.count("${") == 1

    @pytest.mark.parametrize(
        "check, words",
        [(0, "names no location"), (1, "reads another location than the contract names")],
    )
    def test_the_failed_check_is_passed_on_in_forges_words(self, check: int, words: str) -> None:
        lookup = _module(_contract())["data"]["aws_glue_catalog_table"][TABLE]
        said = lookup["lifecycle"]["postcondition"][check]["error_message"]
        output = json.dumps(
            {
                "type": "diagnostic",
                "diagnostic": {
                    "severity": "error",
                    "summary": "Resource postcondition failed",
                    "detail": said,
                },
            }
        )

        refusal = get_iac_plugin("aws").explain_plan_failure(output, _contract(), [])

        assert refusal is not None and refusal.kind == "maintained-table-location"
        assert f"garden.beds {words}" in str(refusal) and "Nothing was changed" in str(refusal)


def _plan(
    *changes: Dict[str, Any], parameters: Optional[Dict[str, str]] = None, prior: bool = True
) -> Dict[str, Any]:
    looked_up = {
        "address": f"data.aws_glue_catalog_table.{TABLE}",
        "mode": "data",
        "values": {"parameters": parameters or {}},
    }
    plan: Dict[str, Any] = {"resource_changes": list(changes)}
    if prior:
        plan["prior_state"] = {"values": {"root_module": {"resources": [looked_up]}}}
    return plan


def _change(kind: str, after: Dict[str, Any], *actions: str) -> Dict[str, Any]:
    return {
        "address": f"{kind}.x",
        "type": kind,
        "mode": "managed",
        "change": {"actions": list(actions or ("create",)), "after": after},
    }


ON_TABLE = [{"database_name": "garden", "name": "beds"}]
GRANT = _change("aws_lakeformation_permissions", {"principal": ANALYST, "table": ON_TABLE})
OURS = {"managed_by": "fluid", "fluid_product_id": "garden.beds"}


def _writes(contract: Dict[str, Any], plan: Any) -> List[Any]:
    return list(get_iac_plugin("aws").unowned_table_writes(contract, lambda: plan))


class TestTwoExposes:
    @pytest.mark.parametrize(
        "change, kind",
        [
            ({"path": "other/"}, "maintained-table-twice"),
            ({"database": "gar", "table": "den_beds"}, "aws-name-collision"),
        ],
    )
    def test_of_one_lookup_at_two_places_are_refused(self, change, kind) -> None:
        second = _expose()
        second["exposeId"] = "again"
        second["binding"]["location"].update(change)
        first = _expose()
        if "table" in change:  # gar.den_beds and gar_den.beds share one key
            first["binding"]["location"].update(database="gar_den", table="beds")

        with pytest.raises(UnsupportedBindingError) as raised:
            get_iac_plugin("aws").emit(_contract(first, second))

        assert raised.value.kind == kind

    def test_of_one_table_at_one_place_pass(self) -> None:
        second = _expose()
        second["exposeId"] = "again"

        assert len(_module(_contract(_expose(), second))["data"]["aws_glue_catalog_table"]) == 1


class TestOwnership:
    @pytest.mark.parametrize(
        "change",
        [
            GRANT,
            _change("aws_lakeformation_permissions", {"table_with_columns": ON_TABLE}, "update"),
            _change("aws_lakeformation_resource_lf_tags", {"table": ON_TABLE}, "delete", "create"),
            _change(
                "aws_lakeformation_data_cells_filter",
                {"table_data": [{"database_name": "garden", "table_name": "beds"}]},
            ),
            _change("aws_lakeformation_resource", {"arn": "arn:aws:s3:::garden-lake/beds"}),
            _change("aws_s3_bucket_policy", {"bucket": "garden-lake"}),
            _change("aws_lakeformation_permissions", {"database": [{"name": "garden"}]}),
            _change("aws_lakeformation_permissions", {"principal": ANALYST}),
        ],
    )
    def test_what_would_govern_an_unmarked_table_is_found(self, change) -> None:
        contract = _governed(registerLocation=True)

        (found,) = _writes(contract, _plan(change))

        assert found.table == "garden.beds" and found.owner is None
        assert found.writes == (change["address"],)

    def test_the_owner_the_marker_names_is_told(self) -> None:
        other = {**OURS, "fluid_product_id": "garden.paths"}

        (found,) = _writes(_governed(), _plan(GRANT, parameters=other))

        assert found.owner == "garden.paths"

    @pytest.mark.parametrize(
        "plan",
        [
            _plan(GRANT, parameters=OURS),
            _plan(_change("aws_lakeformation_permissions", {"table": ON_TABLE}, "no-op")),
            _plan(_change("aws_lakeformation_permissions", {"table": ON_TABLE}, "delete")),
            _plan(_change("aws_s3_object", {"bucket": "garden-lake"})),
        ],
    )
    def test_the_products_own_table_or_no_write_passes(self, plan) -> None:
        assert _writes(_governed(), plan) == []

    def test_names_are_compared_as_glue_keeps_them(self) -> None:
        contract = _governed()
        contract["exposes"][0]["binding"]["location"].update(database="Garden", table="Beds")
        plan = _plan(GRANT)
        looked_up = plan["prior_state"]["values"]["root_module"]["resources"][0]
        (key,) = _module(contract)["data"]["aws_glue_catalog_table"]
        looked_up["address"] = f"data.aws_glue_catalog_table.{key}"

        (found,) = _writes(contract, plan)

        assert found.table == "garden.beds"

    @pytest.mark.parametrize("plan", [None, _plan(GRANT, prior=False)])
    def test_what_cannot_be_read_stops(self, plan) -> None:
        with pytest.raises(UnsupportedBindingError, match="nothing was changed"):
            _writes(_governed(), plan)

    def test_pure_maintenance_reads_no_plan(self) -> None:
        def unread() -> Any:
            raise AssertionError("read")

        assert get_iac_plugin("aws").unowned_table_writes(_contract(), unread) == []


class TestNotices:
    def test_a_build_without_outputs_is_named_once(self) -> None:
        contract = _contract(builds=[{"id": "load", "engine": "dbt"}])

        (note,) = get_iac_plugin("aws").plan_notices(contract)

        assert "load" in note and "beds" in note and "garden-lake" in note
        assert "outputs" in note

    def test_no_note_without_such_a_build(self) -> None:
        contract = _contract(builds=[{"id": "load", "engine": "dbt", "outputs": ["beds"]}])

        assert get_iac_plugin("aws").plan_notices(contract) == []

    def test_a_product_keys_policy_is_the_teams_to_change(self, caplog) -> None:
        _module(_contract(_expose(encryption=True)))

        assert "key's policy" in caplog.text and "by hand" in caplog.text


class TestPackagingGuard:
    def _guard(self, monkeypatch, contract, *addresses: str) -> None:
        monkeypatch.setattr(runner, "tofu_state_list", lambda *_a, **_k: list(addresses))
        engine._guard_packaging_transitions(
            contract,
            ".",
            {},
            argparse.Namespace(),
            logging.getLogger("t"),
            plugin=get_iac_plugin("aws"),
        )

    def test_the_lookup_of_a_maintained_table_is_no_ownership(self, monkeypatch) -> None:
        contract = _contract(packaging={"mode": "isolated"})

        self._guard(monkeypatch, contract, f"data.aws_s3_bucket.{BUCKET}")

    #: What the state holds after an apply of the maintained table alone.
    HELD = (
        f"data.aws_s3_bucket.{BUCKET}",
        f"data.aws_glue_catalog_table.{TABLE}",
        f"aws_s3_object.{CID}_beds_runner",
    )

    def test_a_first_bucket_of_its_own_is_growth(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
        own = _expose("paths", maintained=False, bucket="path-lake", database="walks")
        contract = _contract(_expose(), own, packaging={"mode": "isolated"})

        self._guard(monkeypatch, contract, *self.HELD)

    @pytest.mark.parametrize("bucket", ["path-lake", "garden-lake-2"])
    def test_a_maintained_table_dropped_or_moved_adopts_nothing(self, monkeypatch, bucket) -> None:
        """Its lookup is still in the state."""
        monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
        now = _expose("beds", maintained=bucket != "path-lake", bucket=bucket, database="walks")

        self._guard(monkeypatch, _contract(now, packaging={"mode": "isolated"}), *self.HELD)

    def test_a_dropped_table_without_a_bucket_is_growth_too(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
        now = _expose("paths", maintained=False, bucket="path-lake", database="walks")

        self._guard(monkeypatch, _contract(now, packaging={"mode": "isolated"}), *self.HELD[1:])

    def test_a_pool_bucket_beside_the_lookup_is_still_refused(self, monkeypatch) -> None:
        own = _expose("paths", maintained=False, bucket="pool-lake")
        contract = _contract(_expose(), own, packaging={"mode": "isolated"})

        with pytest.raises(CLIError) as raised:
            self._guard(monkeypatch, contract, *self.HELD, f"data.aws_s3_bucket.{CID}_pool_lake")

        assert raised.value.event == "packaging_transition_blocked"

    def test_a_real_change_from_shared_is_still_refused(self, monkeypatch) -> None:
        contract = _contract(
            _expose(),
            _expose("paths", maintained=False, bucket="pool-lake"),
            packaging={"mode": "isolated"},
        )

        with pytest.raises(CLIError) as raised:
            self._guard(monkeypatch, contract, f"data.aws_s3_bucket.{CID}_pool_lake")

        assert raised.value.event == "packaging_transition_blocked"
