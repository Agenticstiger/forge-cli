# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake binding's declared region is checked against the account at plan time.

``binding.location.region`` names the region the account lives in, and the sovereignty policy
is evaluated on it. Nothing compared it with the account the module is applied to, so a
contract that declared an EU region planned and applied on an account anywhere. The module now
reads the account's region (``data.snowflake_current_account``, which is ``CURRENT_REGION()``)
and a postcondition on it fails the plan when the account is in another region.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional

import pytest

from fluid_build.iac import build_module
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin, validate_snowflake_column_types
from fluid_build.iac.providers.snowflake_region import (
    account_data_key,
    account_region_ids,
    explain_region_failure,
    merge_data,
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]


def _expose(
    expose_id: str,
    region: Optional[Any],
    *,
    fmt: str = "snowflake_table",
    table: str = "LOANS",
    **binding: Any,
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": table}
    if region is not None:
        location["region"] = region
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": "snowflake", "format": fmt, "location": location, **binding},
        "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
    }


def _contract(*exposes: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "exposes": list(exposes),
        **extra,
    }


def _account(contract: Mapping[str, Any]) -> Dict[str, Any]:
    return dict(SnowflakeIacPlugin().emit_data(contract).get("snowflake_current_account") or {})


def _checks(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    (body,) = _account(contract).values()
    return list(body["lifecycle"]["postcondition"])


def test_a_declared_region_reads_the_account_region_and_checks_it() -> None:
    contract = _contract(_expose("loans", "AWS_EU_CENTRAL_2"))
    assert list(_account(contract)) == ["library_lending_loans_v1_account"]
    (check,) = _checks(contract)
    condition = str(check["condition"])
    assert condition.startswith("${can(regex(")
    assert "self.region" in condition
    message = str(check["error_message"])
    assert "binding.location.region AWS_EU_CENTRAL_2" in message
    assert "${self.region}" in message


def test_the_check_adds_nothing_to_the_resources() -> None:
    """The data source holds the check, so it covers every expose kind the module writes."""
    resources = SnowflakeIacPlugin().emit(_contract(_expose("loans", "AWS_EU_CENTRAL_2")))
    for bodies in resources.values():
        for body in (bodies or {}).values():
            assert "precondition" not in ((body or {}).get("lifecycle") or {})


def test_no_declared_region_reads_nothing() -> None:
    assert SnowflakeIacPlugin().emit_data(_contract(_expose("loans", None))) == {}


def test_the_account_data_source_preview_feature_is_enabled() -> None:
    features = SnowflakeIacPlugin().provider_block()["preview_features_enabled"]
    assert "snowflake_current_account_datasource" in features
    assert features == sorted(features)


@pytest.mark.parametrize(
    "expose, extra",
    [
        (_expose("loans", "eu-central-2"), {"packaging": {"mode": "shared", "pool": "lib"}}),
        (_expose("loans", "eu-central-2", fmt="snowflake_view"), {}),
        (
            _expose(
                "loans",
                "eu-central-2",
                fmt="iceberg",
                icebergConfig={"properties": {"external_volume": "SNOWFLAKE_MANAGED"}},
            ),
            {},
        ),
    ],
    ids=["shared-database", "view", "iceberg-table"],
)
def test_every_expose_kind_is_checked(expose: Dict[str, Any], extra: Dict[str, Any]) -> None:
    assert len(_checks(_contract(expose, **extra))) == 1


def test_two_spellings_of_one_region_are_one_account() -> None:
    contract = _contract(
        _expose("loans", "AWS_EU_CENTRAL_2"), _expose("holds", "eu-central-2", table="HOLDS")
    )
    errors, _warnings = validate_snowflake_column_types(contract)
    assert not any("region" in e for e in errors), errors
    assert len(_account(contract)) == 1


def test_two_regions_on_one_account_are_refused() -> None:
    contract = _contract(
        _expose("loans", "AWS_EU_CENTRAL_2"), _expose("holds", "eu-west-1", table="HOLDS")
    )
    with pytest.raises(UnsupportedBindingError, match="one Snowflake account"):
        SnowflakeIacPlugin().emit(contract)
    errors, _warnings = validate_snowflake_column_types(contract)
    assert any("declare different regions" in e for e in errors), errors


@pytest.mark.parametrize(
    "declared, live, same",
    [
        ("AWS_EU_CENTRAL_2", "AWS_EU_CENTRAL_2", True),
        ("aws_eu_central_2", "AWS_EU_CENTRAL_2", True),
        ("PUBLIC.AWS_EU_CENTRAL_2", "AWS_EU_CENTRAL_2", True),
        ("eu-central-2", "AWS_EU_CENTRAL_2", True),
        ("eu-central-2", "AWS_EU_CENTRAL_1", False),
        ("eu-central-1", "AWS_EU_CENTRAL_12", False),
        ("westeurope", "AZURE_WESTEUROPE", True),
        ("switzerlandnorth", "AZURE_SWITZERLANDN", True),
        ("AZURE_SWITZERLANDN", "AZURE_SWITZERLANDN", True),
        ("europe-west2", "GCP_EUROPE_WEST2", True),
        ("us-gov-west-1", "AWS_US_GOV_WEST_1_FHPLUS", True),
        ("AWS_US_GOV_WEST_1", "AWS_US_GOV_WEST_1_FHPLUS", True),
        ("AWS_US_GOV_WEST_1_FHPLUS", "AWS_US_GOV_WEST_1", False),
        ("us-east-1", "AWS_US_EAST_2", False),
        ("eastus", "AZURE_EASTUS2", False),
    ],
)
def test_region_spellings_match_what_the_account_reports(
    declared: str, live: str, same: bool
) -> None:
    """The pattern accepts the account's region id (group removed) in any spelling of the
    declared region: the region id itself, with or without the group, or the cloud's code."""
    assert bool(re.fullmatch(account_region_ids(declared), live)) is same


@pytest.mark.parametrize("declared", ["eu-central-2", "PUBLIC.AWS_EU_CENTRAL_2", "westeurope"])
def test_the_pattern_needs_no_escaping_in_an_opentofu_string(declared: str) -> None:
    assert re.fullmatch(r"[A-Z0-9_^$(?:|)+\[\]-]+", account_region_ids(declared))


_NOT_REGION_NAMES = [
    "eu-central-2}",
    "${var.x}",
    'AWS"EU',
    "eu central",
    "eu\\west",
    "PUBLIC.eu-central-1",
    "a.b",
    "eu-central-1.",
    "AWS_EU_CENTRAL_1.",
    "x..y",
    "a.b.AWS_EU_CENTRAL_1",
    "us_east_1",
    "eu-centr\u0430l-1",
    "\u212aws_eu_central_1",
    "eu-central-1\x00",
    "e" * 65,
]


@pytest.mark.parametrize("region", _NOT_REGION_NAMES + [12, True, ["x"], {"name": "x"}])
def test_a_region_that_is_no_region_name_is_refused(region: Any) -> None:
    contract = _contract(_expose("loans", region))
    with pytest.raises(UnsupportedBindingError, match="binding.location.region"):
        SnowflakeIacPlugin().emit(contract)
    with pytest.raises(UnsupportedBindingError):
        SnowflakeIacPlugin().emit_data(contract)
    errors, _warnings = validate_snowflake_column_types(contract)
    assert any("binding.location.region is" in e for e in errors), errors


@pytest.mark.parametrize(
    "region, says",
    [
        ("EU", "a multi-region"),
        ("us", "a multi-region"),
        ("eur4", "dual-region"),
        ("NAM4", "dual-region"),
        ("asia", "a multi-region"),
        ("AWS-EU-CENTRAL-1", "written with '-' for '_'"),
    ],
)
def test_a_region_no_account_can_be_in_is_refused_with_the_reason(region: str, says: str) -> None:
    """``EU`` passes the sovereignty policy as a jurisdiction, but no account is in it; and a
    Snowflake id written with ``-`` reads as a cloud code no account reports."""
    errors, _warnings = validate_snowflake_column_types(_contract(_expose("loans", region)))
    assert any(says in e for e in errors), errors


@pytest.mark.parametrize(
    "region",
    _NOT_REGION_NAMES
    + ["EU", "AWS-EU-CENTRAL-1", "eu-central-2", " eu-central-2 ", "PUBLIC.AWS_EU_CENTRAL_2"]
    + ["aws_x", "westeurope", "", "   "],
)
def test_validate_and_the_module_judge_a_region_alike(region: str) -> None:
    """What validate passes, the module writes; what it refuses, the module refuses."""
    contract = _contract(_expose("loans", region))
    errors, _warnings = validate_snowflake_column_types(contract)
    try:
        build_module(SnowflakeIacPlugin(), contract)
    except UnsupportedBindingError:
        written = False
    else:
        written = True
    assert written is (not errors), errors


@pytest.mark.parametrize("region", ["", "   "])
def test_an_empty_region_declares_none(region: str) -> None:
    contract = _contract(_expose("loans", region))
    assert SnowflakeIacPlugin().emit_data(contract) == {}
    assert validate_snowflake_column_types(contract)[0] == []


def test_spaces_around_a_region_are_dropped() -> None:
    (check,) = _checks(_contract(_expose("loans", " eu-central-2 ")))
    assert "binding.location.region eu-central-2," in str(check["error_message"])


def test_a_region_the_tables_do_not_know_is_a_plan_note_not_a_warning() -> None:
    def region_notes(region: str) -> list:
        notes = SnowflakeIacPlugin().plan_notices(_contract(_expose("loans", region)))
        return [n for n in notes if "binding.location.region" in n]

    _errors, warnings = validate_snowflake_column_types(_contract(_expose("loans", "aws_x")))
    assert not any("region tables" in w for w in warnings), warnings
    assert any("region tables do not know" in n for n in region_notes("aws_x"))
    assert region_notes("eu-central-2") == []


def test_a_region_still_a_placeholder_when_the_module_is_written_is_refused() -> None:
    contract = _contract(_expose("loans", "{{ env.SHELF_REGION }}"))
    with pytest.raises(UnsupportedBindingError, match="SHELF_REGION"):
        SnowflakeIacPlugin().emit_data(contract)


def test_a_region_filled_in_at_apply_is_left_to_apply() -> None:
    contract = _contract(_expose("loans", "{{ env.SHELF_REGION }}"))
    errors, _warnings = validate_snowflake_column_types(contract)
    assert not any("region" in e for e in errors), errors


def test_the_rendered_module_keeps_the_check_an_expression() -> None:
    """``render_tofu_json`` escapes ``${`` in contract text; the check must stay live."""
    document = json.loads(
        build_module(SnowflakeIacPlugin(), _contract(_expose("loans", "eu-central-2")))
    )
    (body,) = document["data"]["snowflake_current_account"].values()
    (check,) = body["lifecycle"]["postcondition"]
    assert check["condition"].startswith("${can(regex(")
    assert "$${" not in check["condition"] + check["error_message"]
    assert "${self.region}" in check["error_message"]


_HUMAN_OUTPUT = """
Error: Resource postcondition failed

  on main.tf.json line 12, in data.snowflake_current_account.library_lending_loans_v1_account:
  12:         "condition": "${can(regex(...))}",
    |----------------
    | self.region is "AWS_EU_CENTRAL_2"

The contract declares binding.location.region eu-west-1, but the Snowflake
account is in AWS_EU_CENTRAL_2. Point the Snowflake settings at an account in
eu-west-1, or correct binding.location.region.
"""

_JSON_OUTPUT = json.dumps(
    {
        "@level": "error",
        "diagnostic": {
            "summary": "Resource postcondition failed",
            "detail": "The contract declares binding.location.region eu-west-1, but the "
            "Snowflake account is in PUBLIC.AWS_EU_CENTRAL_2. Point the Snowflake settings "
            "at an account in eu-west-1, or correct binding.location.region.",
        },
    }
)


@pytest.mark.parametrize(
    "output, live",
    [(_HUMAN_OUTPUT, "AWS_EU_CENTRAL_2"), (_JSON_OUTPUT, "PUBLIC.AWS_EU_CENTRAL_2")],
    ids=["human", "json"],
)
def test_a_failed_check_is_explained_in_one_line(output: str, live: str) -> None:
    refusal = SnowflakeIacPlugin().explain_plan_failure(output, {}, [])
    assert refusal is not None
    text = str(refusal)
    assert "binding.location.region eu-west-1" in text
    assert f"account is in {live} (eu-central-2)." in text
    assert "\n" not in text
    assert any("eu-west-1" in r for r in refusal.remediation)


def test_a_cut_off_message_still_names_the_declared_region() -> None:
    output = "The contract declares binding.location.region eu-west-1, but the Snowflake acc"
    refusal = SnowflakeIacPlugin().explain_plan_failure(output, {}, [])
    assert refusal is not None
    assert "eu-west-1" in str(refusal)
    assert "does not show" in str(refusal)


def test_a_plan_with_other_errors_is_shown_whole() -> None:
    """The one-line explanation would hide them: the plan's own output is shown instead."""
    two = (
        _JSON_OUTPUT
        + "\n"
        + json.dumps(
            {"@level": "error", "diagnostic": {"summary": "Resource postcondition failed"}}
        )
    )
    assert SnowflakeIacPlugin().explain_plan_failure(two, {}, []) is None
    human = _HUMAN_OUTPUT + "\nError: Invalid reference\n"
    assert SnowflakeIacPlugin().explain_plan_failure(human, {}, []) is None


def test_the_region_explainer_answers_only_its_own_check() -> None:
    """The plugin asks one explainer per module; each matches only its own check's words."""
    other = (
        "Error: Resource postcondition failed\n\nThe role LIBRARY_READER does not exist, or "
        "the role running fluid apply cannot see it."
    )
    assert explain_region_failure(other) is None
    assert SnowflakeIacPlugin().explain_plan_failure(other, {}, []) is None


def test_another_plan_failure_is_not_explained() -> None:
    plugin = SnowflakeIacPlugin()
    assert plugin.explain_plan_failure("Error: 390144 JWT token is invalid", {}, []) is None


def _block(*checks: str, **attrs: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = dict(attrs)
    if checks:
        body["lifecycle"] = {"postcondition": [{"condition": c} for c in checks]}
    return body


def test_parts_on_one_data_source_join_their_checks() -> None:
    """Each module contributes its own part; one ``snowflake_current_account`` block carries
    every check on the account, in order."""
    merged = merge_data(
        {"snowflake_current_account": {"a": _block("region")}},
        {"snowflake_current_account": {"a": _block("account")}},
        {"snowflake_account_roles": {"r": _block("roles", like="SHELF_%")}},
        {},
    )
    checks = merged["snowflake_current_account"]["a"]["lifecycle"]["postcondition"]
    assert [c["condition"] for c in checks] == ["region", "account"]
    assert merged["snowflake_account_roles"]["r"]["like"] == "SHELF_%"


def test_merging_leaves_each_part_as_it_was() -> None:
    first = {"snowflake_current_account": {"a": _block("region")}}
    merge_data(first, {"snowflake_current_account": {"a": _block("account")}})
    assert len(first["snowflake_current_account"]["a"]["lifecycle"]["postcondition"]) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"lifecycle": "x"},
        {"lifecycle": {"postcondition": "x"}},
        {"lifecycle": {"ignore_changes": []}},
    ],
)
def test_a_part_with_a_lifecycle_that_is_not_checks_is_refused(body: Dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="data.snowflake_current_account.a"):
        merge_data({"snowflake_current_account": {"a": body}})


def test_a_part_with_no_lifecycle_joins_one_with_checks() -> None:
    checks = {"lifecycle": {"postcondition": [{"condition": "region"}]}}
    for parts in (
        ({"d": {"a": checks}}, {"d": {"a": {"lifecycle": None}}}),
        ({"d": {"a": {"lifecycle": None}}}, {"d": {"a": checks}}),
    ):
        merged = merge_data(*parts)
        assert merged["d"]["a"]["lifecycle"]["postcondition"] == [{"condition": "region"}]


def test_a_block_that_is_not_a_mapping_is_refused() -> None:
    with pytest.raises(ValueError, match="data.d.a"):
        merge_data({"d": {"a": ["region"]}})


def test_the_merged_tree_shares_nothing_with_the_parts() -> None:
    part = {"snowflake_account_roles": {"r": {"filter": {"like": "SHELF_%"}}}}
    merged = merge_data(part)
    merged["snowflake_account_roles"]["r"]["filter"]["like"] = "GYM_%"
    assert part["snowflake_account_roles"]["r"]["filter"]["like"] == "SHELF_%"


def test_two_parts_that_disagree_on_a_block_are_refused() -> None:
    with pytest.raises(ValueError, match="data.snowflake_account_roles.r"):
        merge_data(
            {"snowflake_account_roles": {"r": _block(like="SHELF_%")}},
            {"snowflake_account_roles": {"r": _block(like="GYM_%")}},
        )


@pytest.mark.parametrize("group", ["PUBLIC", "SHELF_GROUP", "public"])
def test_an_account_outside_the_public_region_group_is_matched_without_the_group(
    group: str,
) -> None:
    """``CURRENT_REGION()`` reads ``<group>.<region>`` for an account outside the PUBLIC group:
    the check and verify compare the region after the group."""
    (check,) = _checks(_contract(_expose("loans", "eu-central-2")))
    assert 'reverse(split(".", upper(self.region)))[0]' in str(check["condition"])
    live = f"{group}.AWS_EU_CENTRAL_2".upper().rsplit(".", 1)[-1]
    assert re.fullmatch(account_region_ids("eu-central-2"), live)


def test_the_account_check_in_state_is_no_container_for_the_ownership_guard() -> None:
    """The check data source lands in state; the packaging guard reads only container data
    sources, so a shared product with a region is judged as one without."""
    from fluid_build.iac.transition import detect_ownership_transitions

    contract = _contract(
        _expose("loans", "eu-central-2"), packaging={"mode": "shared", "pool": "lib"}
    )
    table = "snowflake_table.library_lending_loans_v1_SHELF_DB_LENDING_LOANS"
    check = f"data.snowflake_current_account.{account_data_key(contract)}"
    for state in ([table], [table, check]):
        assert detect_ownership_transitions(contract, state) == ()
    isolated = dict(contract, packaging={"mode": "isolated"})
    imports = ["snowflake_database.library_lending_loans_v1_SHELF_DB"]
    assert detect_ownership_transitions(
        isolated, [table, check], import_candidates=imports
    ) == detect_ownership_transitions(isolated, [table], import_candidates=imports)
