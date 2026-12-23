# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake binding's declared account is checked against the account at plan time.

``binding.location.account`` names the account a binding lives in, and ``fluid verify`` signs in
to it. The apply engine never read it, so a contract that named one account could be applied to
another. The module now reads the account it is connected to (``data.snowflake_current_account``,
the block the region check reads) and a postcondition fails the plan when a declared account
locator is another one.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

from fluid_build.iac import build_module, runner
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_account
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.iac.providers.snowflake_region import merge_data

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_TOFU = runner.tofu_path()
_needs_tofu = pytest.mark.skipif(_TOFU is None, reason="the `tofu` binary is not on PATH")


@pytest.fixture(autouse=True)
def _no_profile_of_this_machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A check given no ``SNOWFLAKE_CONFIG_PATH`` reads ``~/.snowflake/config``: not this machine's."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _expose(
    account: Optional[Any] = None,
    *,
    expose_id: str = "loans",
    table: str = "LOANS",
    region: Optional[str] = None,
    properties_account: Optional[Any] = None,
    **binding: Any,
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": table}
    if account is not None:
        location["account"] = account
    if region is not None:
        location["region"] = region
    body: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": location,
        **binding,
    }
    if properties_account is not None:
        body["properties"] = {"account": properties_account}
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": body,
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


def _data(contract: Mapping[str, Any]) -> Dict[str, Any]:
    return dict(SnowflakeIacPlugin().emit_data(contract).get("snowflake_current_account") or {})


def _checks(contract: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    (body,) = _data(contract).values()
    return list(body["lifecycle"]["postcondition"])


def _evaluate(expression: str, workdir: Path) -> Any:
    """What ``tofu`` computes for ``expression``: the one output of a module that holds nothing
    else. No call reads standard input."""
    assert _TOFU is not None
    module = {"output": {"value": {"value": "${" + expression + "}"}}}
    (workdir / "main.tf.json").write_text(json.dumps(module))
    for args in (
        ("init", "-input=false", "-no-color"),
        ("apply", "-auto-approve", "-input=false", "-no-color"),
    ):
        run = subprocess.run(
            [_TOFU, *args],
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert run.returncode == 0, run.stderr or run.stdout
    out = subprocess.run(
        [_TOFU, "output", "-json", "-no-color"],
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr or out.stdout
    return json.loads(out.stdout)["value"]["value"]


def _condition(contract: Mapping[str, Any]) -> str:
    """The emitted account condition as ``tofu`` reads it from the module (``${...}`` off)."""
    document = json.loads(build_module(SnowflakeIacPlugin(), contract))
    (body,) = document["data"]["snowflake_current_account"].values()
    expression = body["lifecycle"]["postcondition"][-1]["condition"]
    assert expression.startswith("${") and expression.endswith("}")
    return expression[2:-1]


def test_a_declared_locator_reads_the_account_and_checks_it() -> None:
    contract = _contract(_expose("xy12345"))
    assert list(_data(contract)) == ["library_lending_loans_v1_account"]
    (check,) = _checks(contract)
    condition = str(check["condition"])
    assert condition.startswith("${try(")
    assert "self.account" in condition
    assert "different account" in str(check["error_message"])


def test_the_check_holds_no_text_of_the_account() -> None:
    contract = _contract(_expose("xy12345.eu-central-1"))
    text = json.dumps(_data(contract)).lower()
    assert "xy12345" not in text
    assert "eu_central_1" not in text
    assert "eu-central-1" not in text


def test_no_declared_account_adds_nothing() -> None:
    assert SnowflakeIacPlugin().emit_data(_contract(_expose(None))) == {}


def test_an_organization_account_name_is_not_checked_by_the_module() -> None:
    contract = _contract(_expose("shelforg-main_acct"))
    assert SnowflakeIacPlugin().emit_data(contract) == {}
    assert snowflake_account.org_account_declarations(contract) == [
        (
            "exposes[loans].binding.location.account",
            snowflake_account.Account("org", org="shelforg", name="main_acct"),
        )
    ]


def test_the_account_and_region_checks_share_one_block() -> None:
    contract = _contract(_expose("xy12345", region="eu-central-1"))
    assert list(_data(contract)) == ["library_lending_loans_v1_account"]
    checks = _checks(contract)
    assert len(checks) == 2
    assert "region" in str(checks[0]["error_message"]).lower()
    assert "different account" in str(checks[1]["error_message"])


def test_the_same_account_on_two_exposes_is_one_check() -> None:
    contract = _contract(_expose("XY12345"), _expose("xy12345", expose_id="fines", table="FINES"))
    assert len(_checks(contract)) == 1


def test_the_contracts_own_binding_and_properties_are_read() -> None:
    contract = _contract(
        _expose(None, properties_account="xy12345"),
        binding={"platform": "snowflake", "location": {"account": "ab67890"}},
    )
    with pytest.raises(UnsupportedBindingError) as caught:
        SnowflakeIacPlugin().emit_data(contract)
    assert caught.value.kind == "snowflake-account"
    assert [label for label, _ in snowflake_account.declared_accounts(contract)] == [
        "binding.location.account",
        "exposes[loans].binding.properties.account",
    ]


def test_a_glue_iceberg_binding_names_an_aws_account_not_a_snowflake_one() -> None:
    glue = _expose("123456789012")
    glue["binding"]["format"] = "iceberg"
    glue["binding"]["location"].update(
        {"catalog": "glue", "iam_role_arn": "arn:aws:iam::123456789012:role/shelf"}
    )
    contract = _contract(glue)
    assert list(snowflake_account.declared_accounts(contract)) == []
    assert SnowflakeIacPlugin().emit_data(contract) == {}


def test_a_blank_account_names_none() -> None:
    assert list(snowflake_account.declared_accounts(_contract(_expose("   ")))) == []


@pytest.mark.parametrize(
    "account, locator_form",
    [
        ("xy12345", True),
        ("XY12345.eu-central-1", True),
        ("xy12345.eu-central-1.aws", True),
        ("xy12345.eu-central-1.snowflakecomputing.com", True),
        ("https://xy12345.eu-central-1.snowflakecomputing.com", True),
        ("shelforg-main", False),
        ("shelforg-main.privatelink", False),
        ("shelforg-main.snowflakecomputing.com", False),
    ],
)
def test_the_form_of_each_spelling(account: str, locator_form: bool) -> None:
    contract = _contract(_expose(account))
    assert bool(_data(contract)) is locator_form
    assert bool(snowflake_account.org_account_declarations(contract)) is (not locator_form)


@pytest.mark.parametrize(
    "account",
    ["xy 12345", "a/b/c", "xy12345..eu", "x" * 2 + "@", 12.5],
    ids=["space", "path", "empty-segment", "at-sign", "float"],
)
def test_an_account_that_is_no_identifier_is_refused(account: Any) -> None:
    findings = snowflake_account.account_findings(_contract(_expose(account)))
    assert [f.kind for f in findings] == ["snowflake-account"]
    assert "exposes[loans].binding.location.account" in str(findings[0])


def test_two_different_locators_are_refused_and_an_org_name_beside_one_is_not() -> None:
    different = _contract(_expose("xy12345"), _expose("ab67890", expose_id="b", table="B"))
    (finding,) = snowflake_account.account_findings(different)
    assert "different accounts" in str(finding)
    mixed = _contract(_expose("xy12345"), _expose("shelforg-main", expose_id="b", table="B"))
    assert snowflake_account.account_findings(mixed) == []
    two_orgs = _contract(_expose("shelforg-a"), _expose("shelforg-b", expose_id="b", table="B"))
    assert len(snowflake_account.account_findings(two_orgs)) == 1


def test_a_region_of_the_same_locator_is_not_a_second_account() -> None:
    contract = _contract(_expose("xy12345"), _expose("xy12345.eu-central-1", expose_id="b"))
    assert snowflake_account.account_findings(contract) == []
    assert len(_checks(contract)) == 2


def test_a_secret_named_placeholder_is_refused_and_another_waits_for_apply() -> None:
    secret = _contract(_expose("{{ env.SNOWFLAKE_PASSWORD }}"))
    (finding,) = snowflake_account.account_findings(secret)
    assert "secret" in str(finding)
    plain = _contract(_expose("{{ env.SNOWFLAKE_ACCOUNT }}"))
    assert snowflake_account.account_findings(plain) == []
    with pytest.raises(UnsupportedBindingError) as caught:
        SnowflakeIacPlugin().emit_data(plain)
    assert caught.value.kind == "snowflake-account"
    assert "placeholder" in str(caught.value)


def test_the_emitter_refuses_what_the_check_cannot_compare() -> None:
    with pytest.raises(UnsupportedBindingError) as caught:
        SnowflakeIacPlugin().emit_data(_contract(_expose("xy 12345")))
    assert caught.value.kind == "snowflake-account"


def test_merge_data_joins_the_account_check_with_the_region_check() -> None:
    contract = _contract(_expose("xy12345", region="eu-central-1"))
    from fluid_build.iac.providers.snowflake_region import emit_account_data

    merged = merge_data(emit_account_data(contract), snowflake_account.emit_account_data(contract))
    (body,) = merged["snowflake_current_account"].values()
    assert len(body["lifecycle"]["postcondition"]) == 2


# --- the explainer ---------------------------------------------------------------------------

_ACCOUNT_MESSAGE = (
    "The contract declares a binding.location.account (not written in this module), but the "
    "Snowflake session is connected to a different account. Point the Snowflake settings "
    "(SNOWFLAKE_ACCOUNT, SNOWFLAKE_ORGANIZATION_NAME and SNOWFLAKE_ACCOUNT_NAME) at the "
    "account the contract names, or correct binding.location.account in the contract."
)


def _human(*messages: str) -> str:
    """``tofu plan -no-color``'s output for one failed check per message."""
    return "\n".join(
        "Error: Resource postcondition failed\n\n  on main.tf.json line 12, in "
        f"data.snowflake_current_account.library_lending_loans_v1_account:\n\n{m}\n"
        for m in messages
    )


def test_the_plan_failure_is_one_clean_line() -> None:
    refusal = snowflake_account.explain_account_failure(_human(_ACCOUNT_MESSAGE))
    assert isinstance(refusal, UnsupportedBindingError)
    assert refusal.kind == "snowflake-account"
    assert "different account" in str(refusal)
    assert "Nothing was applied" in str(refusal)
    assert "SNOWFLAKE_ACCOUNT" in " ".join(refusal.remediation)


def test_the_plan_failure_is_found_wrapped_and_in_json() -> None:
    wrapped = _human(_ACCOUNT_MESSAGE.replace(" ", "\n", 9))
    assert snowflake_account.explain_account_failure(wrapped) is not None
    as_json = json.dumps(
        {
            "@level": "error",
            "@message": "Error: Resource postcondition failed",
            "x": _ACCOUNT_MESSAGE,
        }
    )
    assert snowflake_account.explain_account_failure(as_json) is not None


@pytest.mark.parametrize(
    "other",
    [
        "The contract declares binding.location.region AWS_EU_CENTRAL_1, but the Snowflake",
        "boom",
    ],
    ids=["region-check", "another-error"],
)
def test_it_answers_whatever_else_failed_and_shows_none_of_the_output(other: str) -> None:
    """``tofu``'s output of a failed account check holds the account of the session, in the
    values of the diagnostic, so none of it may be what the user is shown."""
    values = {"traversal": "self.account", "statement": 'is "DEVLOC99"'}
    errors = [
        {
            "@level": "error",
            "diagnostic": {"severity": "error", "detail": detail, "snippet": {"values": found}},
        }
        for detail, found in ((_ACCOUNT_MESSAGE, [values]), (other, []))
    ]
    output = "\n".join(json.dumps(error, separators=(",", ":")) for error in errors)

    refusal = SnowflakeIacPlugin().explain_plan_failure(output, {}, [])

    assert refusal is not None and refusal.kind == "snowflake-account"
    shown = str(refusal) + " ".join(refusal.remediation)
    assert "DEVLOC99" not in shown and "DEVLOC99" in output


@pytest.mark.parametrize(
    "output", ["", "Error: boom", "Plan: 3 to add, 0 to change, 0 to destroy."]
)
def test_other_output_is_not_explained(output: str) -> None:
    assert snowflake_account.explain_account_failure(output) is None


def test_the_plugin_chain_answers_for_the_account_check_and_not_the_others() -> None:
    from fluid_build.iac.providers.snowflake_region import explain_region_failure

    plugin = SnowflakeIacPlugin()
    output = _human(_ACCOUNT_MESSAGE)
    refusal = plugin.explain_plan_failure(output, {}, [])
    assert refusal is not None and refusal.kind == "snowflake-account"
    assert explain_region_failure(output) is None
    region = _human(
        "The contract declares binding.location.region AWS_EU_CENTRAL_1, but the Snowflake "
        "account is in AWS_EU_WEST_1. Point the Snowflake settings at an account in "
        "AWS_EU_CENTRAL_1, or correct binding.location.region."
    )
    answered = plugin.explain_plan_failure(region, {}, [])
    assert answered is not None and answered.kind == "snowflake-region"
    assert snowflake_account.explain_account_failure(region) is None


# --- the condition as OpenTofu reads it ------------------------------------------------------


@_needs_tofu
@pytest.mark.parametrize(
    "declared, live_account, live_region, same",
    [
        ("xy12345", "XY12345", "AWS_EU_CENTRAL_1", True),
        ("xy12345", "xy12345", "PUBLIC.AWS_EU_CENTRAL_1", True),
        ("XY12345", "AB67890", "AWS_EU_CENTRAL_1", False),
        ("xy12345.eu-central-1", "XY12345", "AWS_EU_CENTRAL_1", True),
        ("xy12345.eu-central-1", "XY12345", "SHELF_GROUP.AWS_EU_CENTRAL_1", True),
        ("xy12345.eu-central-1", "XY12345", "AWS_EU_WEST_1", False),
        ("xy12345.eu-central-1.aws", "AB67890", "AWS_EU_CENTRAL_1", False),
        ("xy12345.eu-central-1.snowflakecomputing.com", "XY12345", "AWS_EU_CENTRAL_1", True),
    ],
)
def test_the_condition_holds_only_for_the_declared_account(
    declared: str, live_account: str, live_region: str, same: bool, tmp_path: Path
) -> None:
    expression = (
        _condition(_contract(_expose(declared)))
        .replace("self.account", json.dumps(live_account))
        .replace("self.region", json.dumps(live_region))
    )
    assert _evaluate(expression, tmp_path) is same


@_needs_tofu
def test_an_account_the_session_does_not_report_fails_the_check(tmp_path: Path) -> None:
    expression = _condition(_contract(_expose("xy12345"))).replace("self.account", "null")
    assert _evaluate(expression, tmp_path) is False


# --- an organization-account name, checked before the plan -----------------------------------


def _env(org: Optional[str] = None, name: Optional[str] = None, **extra: str) -> Dict[str, str]:
    env = dict(extra)
    if org is not None:
        env["SNOWFLAKE_ORGANIZATION_NAME"] = org
    if name is not None:
        env["SNOWFLAKE_ACCOUNT_NAME"] = name
    return env


@pytest.mark.parametrize(
    "declared, org, name",
    [
        ("shelforg-main", "shelforg", "main"),
        ("SHELFORG-Main", "shelforg", "MAIN"),
        ("shelforg-main_acct", "SHELFORG", "main-acct"),
        ("shelforg-main.snowflakecomputing.com", "shelforg", "main"),
        ("shelforg-main.privatelink", "shelforg", "main"),
    ],
)
def test_the_declared_account_name_is_the_one_the_provider_is_given(
    declared: str, org: str, name: str
) -> None:
    plugin = SnowflakeIacPlugin()
    assert plugin.check_session(_contract(_expose(declared)), _env(org, name)) == []


def test_another_account_name_stops_before_the_plan() -> None:
    plugin = SnowflakeIacPlugin()
    for org, name in (("shelforg", "other"), ("otherorg", "main"), ("shelf", "org-main")):
        with pytest.raises(UnsupportedBindingError) as caught:
            plugin.check_session(_contract(_expose("shelforg-main")), _env(org, name))
        assert caught.value.kind == "snowflake-account"
        text = str(caught.value)
        assert "exposes[loans].binding.location.account" in text
        assert "shelforg" not in text and org not in text.replace("SNOWFLAKE_ACCOUNT", "")
        assert "Nothing was applied" in text


def test_a_session_that_names_no_account_name_is_not_compared() -> None:
    plugin = SnowflakeIacPlugin()
    contract = _contract(_expose("shelforg-main"))
    assert len(plugin.check_session(contract, {})) == 1
    assert len(plugin.check_session(contract, {"SNOWFLAKE_ACCOUNT": "xy12345"})) == 1
    assert len(plugin.check_session(contract, _env("shelforg", None))) == 1


def test_a_contract_that_names_no_organization_account_is_nothing_to_compare() -> None:
    plugin = SnowflakeIacPlugin()
    assert plugin.check_session(_contract(_expose(None)), {}) == []
    assert plugin.check_session(_contract(_expose("xy12345")), _env("a", "b")) == []


def test_each_declared_name_is_compared() -> None:
    plugin = SnowflakeIacPlugin()
    contract = _contract(
        _expose("shelforg-main"),
        _expose("shelforg-main", expose_id="fines", table="FINES"),
    )
    assert plugin.check_session(contract, _env("shelforg", "main")) == []
    with pytest.raises(UnsupportedBindingError):
        plugin.check_session(contract, _env("shelforg", "elsewhere"))


def test_fluid_validate_refuses_an_account_nobody_reads_and_never_shows_it() -> None:
    from fluid_build.iac.providers.snowflake import validate_snowflake_column_types

    errors, _warnings = validate_snowflake_column_types(_contract(_expose("zq 98765")))
    assert any("exposes[loans].binding.location.account" in e for e in errors)
    assert not any("zq 98765" in e for e in errors)
    # An account written as a placeholder is judged once apply has filled it in, and a name
    # Snowflake reads in either form passes.
    for account in ("{{ env.SNOWFLAKE_ACCOUNT }}", "shelforg-main", "xy12345.eu-central-1"):
        assert validate_snowflake_column_types(_contract(_expose(account)))[0] == []
