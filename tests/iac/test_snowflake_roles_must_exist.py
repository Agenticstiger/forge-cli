# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every role a Snowflake grant, mask or row filter names must exist before anything applies.

The module reads each role with ``data.snowflake_account_roles`` and a postcondition checks
the exact name is among the rows, so the plan stops, naming the role, before any change. A
grant to a missing role used to fail half way through an apply, and a mask or row filter that
named one covered nobody, which left the column or the rows readable.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.iac.module import build_module
from fluid_build.iac.providers import snowflake_governance as sg
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = pytest.mark.unit

_TOFU = shutil.which("tofu")


def _contract(
    *,
    grants: Optional[List[Dict[str, Any]]] = None,
    authz: Optional[Dict[str, Any]] = None,
    legacy: Optional[List[Dict[str, Any]]] = None,
    platform: str = "snowflake",
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": "plots",
        "binding": {
            "platform": platform,
            "format": "snowflake_table",
            "location": {"database": "GARDEN_DB", "schema": "ALLOTMENTS", "table": "PLOTS"},
        },
        "contract": {
            "schema": [
                {"name": "PLOT_ID", "type": "integer", "required": True},
                {"name": "HOLDER_PHONE", "type": "string"},
                {"name": "BED", "type": "string"},
            ]
        },
    }
    if authz:
        expose["policy"] = {"authz": authz}
    contract: Dict[str, Any] = {"id": "garden.plots", "exposes": [expose]}
    if grants:
        contract["accessPolicy"] = {"grants": grants}
    if legacy:
        contract["security"] = {"access_control": {"grants": legacy}}
    return contract


def _checks(contract: Dict[str, Any]) -> Dict[str, Any]:
    return SnowflakeIacPlugin().emit_data(contract).get("snowflake_account_roles", {})


def _looked_up(contract: Dict[str, Any]) -> List[str]:
    return sorted(body["like"] for body in _checks(contract).values())


GOVERNED = _contract(
    grants=[{"principal": "role:KEEPER", "permissions": ["read"]}],
    authz={
        "readers": ["role:VISITOR"],
        "writers": ["role:WARDEN"],
        "columnRestrictions": [
            {"principal": "role:VISITOR", "columns": ["HOLDER_PHONE"], "access": "deny"},
            {
                "principal": "role:HELPER",
                "columns": ["HOLDER_PHONE"],
                "access": "mask",
                "mask": "last_four",
            },
        ],
        "rowFilters": [{"principal": "role:NEIGHBOUR", "where": "BED = 'NORTH'"}],
    },
)


def test_every_role_a_grant_mask_or_filter_names_is_looked_up_once() -> None:
    assert _looked_up(GOVERNED) == ["HELPER", "KEEPER", "NEIGHBOUR", "VISITOR", "WARDEN"]


def test_the_compiled_specs_carry_the_roles_they_cover() -> None:
    columns = [("PLOT_ID", "NUMBER(38,0)"), ("HOLDER_PHONE", "VARCHAR"), ("BED", "VARCHAR")]
    spec = sg.compile_governance(
        GOVERNED, GOVERNED["exposes"][0], 0, columns=columns, table="PLOTS"
    )
    assert [mask.roles for mask in spec.masks] == [("HELPER", "VISITOR")]
    assert spec.row_policy is not None and spec.row_policy.roles == ("NEIGHBOUR",)
    assert spec.roles == ("HELPER", "KEEPER", "NEIGHBOUR", "VISITOR", "WARDEN")


def test_a_contract_that_names_no_role_reads_nothing() -> None:
    assert SnowflakeIacPlugin().emit_data(_contract()) == {}
    other = _contract(
        grants=[{"principal": "role:KEEPER", "permissions": ["read"]}], platform="databricks"
    )
    assert SnowflakeIacPlugin().emit_data(other) == {}


def test_a_quoted_role_keeps_its_case_and_the_like_pattern_escapes_a_backslash() -> None:
    contract = _contract(
        grants=[
            {"principal": 'role:"Seed\\Bank%"', "permissions": ["read"]},
            {"principal": "role:SEED_BANK", "permissions": ["read"]},
            {"principal": 'role:"seed_bank"', "permissions": ["read"]},
        ]
    )
    checks = _checks(contract)
    assert sorted(body["like"] for body in checks.values()) == [
        "SEED_BANK",
        "Seed\\\\Bank%",
        "seed_bank",
    ]
    # One data source per exact name: the case and the folded characters keep them apart.
    assert len(checks) == 3


def test_the_condition_holds_no_contract_text_and_the_message_names_the_role() -> None:
    contract = _contract(
        grants=[{"principal": 'role:"Bed ${var.x} %{if}"', "permissions": ["read"]}]
    )
    (body,) = _checks(contract).values()
    (check,) = body["lifecycle"]["postcondition"]
    assert "Bed" not in check["condition"]
    assert "Bed ${var.x} %{if}" in check["error_message"]
    assert "SHOW ROLES returns no role of that exact name" in check["error_message"]
    # Rendered, the role's text is a literal: OpenTofu would otherwise read it as a template.
    rendered = json.loads(build_module(SnowflakeIacPlugin(), contract))
    (data,) = rendered["data"]["snowflake_account_roles"].values()
    message = data["lifecycle"]["postcondition"][0]["error_message"]
    assert "$${var.x} %%{if}" in message
    assert data["lifecycle"]["postcondition"][0]["condition"].startswith("${contains(")


def test_the_module_reads_the_roles_beside_its_resources() -> None:
    rendered = json.loads(build_module(SnowflakeIacPlugin(), GOVERNED))
    assert sorted(b["like"] for b in rendered["data"]["snowflake_account_roles"].values()) == [
        "HELPER",
        "KEEPER",
        "NEIGHBOUR",
        "VISITOR",
        "WARDEN",
    ]
    assert "snowflake_grant_privileges_to_account_role" in rendered["resource"]


def _hcl_string(text: str) -> str:
    return json.dumps(text)


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize(
    ("role", "rows", "found"),
    [
        ("KEEPER", ["KEEPER"], True),
        ("KEEPER", ["keeper"], False),
        ("KEEP%", ["KEEPER"], False),
        # LIKE reads _ as any one character: the pattern finds KEEPXER, the name does not.
        ("KEEP_ER", ["KEEPXER"], False),
        ("KEEP_ER", ["KEEPXER", "KEEP_ER"], True),
        ("Seed\\Bank", ["Seed\\Bank"], True),
        ("Seed\\Bank", ["SeedBank"], False),
        ("KEEPER", [], False),
    ],
)
def test_the_condition_finds_only_the_exact_name(
    role: str, rows: List[str], found: bool, tmp_path: Path
) -> None:
    """The postcondition evaluated by OpenTofu itself, with the data source's ``like`` and
    rows put in place of ``self``: only the exact stored name passes."""
    contract = _contract(grants=[{"principal": f'role:"{role}"', "permissions": ["read"]}])
    (body,) = _checks(contract).values()
    condition = body["lifecycle"]["postcondition"][0]["condition"][2:-1]
    table = (
        "["
        + ", ".join("{show_output = [{name = " + _hcl_string(name) + "}]}" for name in rows)
        + "]"
    )
    expression = condition.replace("self.account_roles", table).replace(
        "self.like", _hcl_string(body["like"])
    )
    assert _evaluate(expression, tmp_path) is found


def _tofu(tmp_path: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    """``tofu <args>`` in ``tmp_path``, with nothing on stdin."""
    run = subprocess.run(
        [str(_TOFU), *args],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr or run.stdout
    return run


def _evaluate(expression: str, tmp_path: Path) -> Any:
    """``expression`` as OpenTofu evaluates it: the output of a module with no provider,
    applied to a local state. ``tofu console`` would read it from stdin, which the
    setup-opentofu wrapper that is ``tofu`` on CI's PATH never passes on, so it would wait."""
    (tmp_path / "main.tf").write_text(
        f'output "value" {{\n  value = {expression}\n}}\n', encoding="utf-8"
    )
    _tofu(tmp_path, "init", "-input=false", "-no-color")
    _tofu(tmp_path, "apply", "-auto-approve", "-input=false", "-no-color")
    return json.loads(_tofu(tmp_path, "output", "-json", "value").stdout)


def _diagnostic(context: str, detail: str, severity: str = "error") -> str:
    return json.dumps(
        {
            "@level": severity,
            "type": "diagnostic",
            "diagnostic": {
                "severity": severity,
                "summary": "Resource postcondition failed",
                "detail": detail,
                "snippet": {"context": context},
            },
        }
    )


def test_a_plan_stopped_on_a_role_is_explained_in_full() -> None:
    """The raw output is a run of JSON lines whose tail cuts the message: the explanation
    gives each role's message whole, once, and leaves every other failure alone."""
    gone = f"the Snowflake role KEEPER_GONE, and {sg.ROLE_NOT_FOUND}"
    lost = f"the Snowflake role HELPER_GONE, and {sg.ROLE_NOT_FOUND}"
    output = "\n".join(
        [
            '{"@level":"info","type":"version"}',
            _diagnostic("data.snowflake_account_roles.garden_plots_role_KEEPER_GONE", gone),
            _diagnostic("data.snowflake_account_roles.garden_plots_role_KEEPER_GONE", gone),
            _diagnostic("data.snowflake_account_roles.garden_plots_role_HELPER_GONE", lost),
            "not json {",
        ]
    )
    refusal = SnowflakeIacPlugin().explain_plan_failure(output, GOVERNED, [])
    assert refusal is not None
    assert refusal.kind == "snowflake-role-missing"
    assert str(refusal) == f"{gone} {lost}"
    assert refusal.remediation and "Nothing was changed" in refusal.remediation[0]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "Error: something else",
        _diagnostic("snowflake_table.garden_plots_PLOTS", "some other failure"),
        _diagnostic("data.snowflake_account_roles.x", sg.ROLE_NOT_FOUND, severity="warning"),
        # Snowflake refused the read itself: the raw output, redacted, says why.
        _diagnostic("data.snowflake_account_roles.x", "390100 (08004): sign-in refused"),
        # Another module's check on the account (its region): that module explains it.
        _diagnostic(
            "data.snowflake_current_account.garden_plots_account",
            "The contract declares binding.location.region eu-west-1, but the Snowflake "
            "account is in AWS_EU_CENTRAL_2. Point the Snowflake settings at an account in "
            "eu-west-1, or correct binding.location.region.",
        ),
        "Error: Resource postcondition failed\n\nThe contract declares "
        "binding.location.region eu-west-1, but the Snowflake account is in AWS_EU_CENTRAL_2.",
    ],
)
def test_the_role_explanation_leaves_every_other_failure_alone(output: str) -> None:
    assert sg.missing_role_failure(output) is None


_REGION_FAILED = _diagnostic(
    "data.snowflake_current_account.garden_plots_account",
    "The contract declares binding.location.region eu-west-1, but the Snowflake account is in "
    "AWS_EU_CENTRAL_2. Point the Snowflake settings at an account in eu-west-1, or correct "
    "binding.location.region.",
)
_ROLE_FAILED = _diagnostic(
    "data.snowflake_account_roles.garden_plots_role_KEEPER_GONE",
    f"the Snowflake role KEEPER_GONE, and {sg.ROLE_NOT_FOUND}",
)


@pytest.mark.parametrize(
    "other",
    [
        _REGION_FAILED,
        _diagnostic("data.snowflake_account_roles.y", "390100 (08004): sign-in refused"),
        _diagnostic("snowflake_table.garden_plots_PLOTS", "some other failure"),
        "Error: Invalid provider configuration",
    ],
    ids=["region", "read-refused", "resource", "human-error"],
)
def test_a_role_failure_beside_another_error_is_not_explained(other: str) -> None:
    """A plan that stopped on a role and on something else too gets no explanation: one that
    named only the role would hide the other error, so the whole output is shown instead."""
    output = "\n".join([_ROLE_FAILED, other])
    assert sg.missing_role_failure(output) is None
    assert SnowflakeIacPlugin().explain_plan_failure(output, GOVERNED, []) is None


@pytest.mark.parametrize(
    "output, kind",
    [
        (_REGION_FAILED, "snowflake-region"),
        (_ROLE_FAILED, "snowflake-role-missing"),
        ("Error: something else", None),
    ],
    ids=["region", "role", "other"],
)
def test_the_plugin_explains_each_check_that_failed_alone(output: str, kind: Optional[str]) -> None:
    refusal = SnowflakeIacPlugin().explain_plan_failure(output, GOVERNED, [])
    assert (refusal.kind if refusal is not None else None) == kind


def test_a_module_reads_the_account_region_and_the_roles_together() -> None:
    """The region check and the role checks are each a data source of their own: a contract
    that declares a region and names roles gets both, merged into one ``data`` sub-tree."""
    contract = _contract(grants=[{"principal": "role:KEEPER", "permissions": ["read"]}])
    contract["exposes"][0]["binding"]["location"]["region"] = "eu-west-1"
    data = SnowflakeIacPlugin().emit_data(contract)
    assert sorted(data) == ["snowflake_account_roles", "snowflake_current_account"]
    (check,) = data["snowflake_account_roles"].values()
    assert check["like"] == "KEEPER"


def test_each_check_looks_for_the_name_the_grant_and_the_policies_use() -> None:
    """The name a check compares is the one the module grants to (the provider quotes it, so
    its case is kept) and the one the policy bodies ask IS_ROLE_IN_SESSION about, quoted too:
    an unquoted contract name is upper case in all three, a quoted one as written."""
    contract = _contract(
        grants=[{"principal": 'role:"Seed_Bank"', "permissions": ["read"]}],
        authz={
            "readers": ["role:keeper"],
            "columnRestrictions": [
                {"principal": 'role:"Seed_Bank"', "columns": ["HOLDER_PHONE"], "access": "deny"}
            ],
            "rowFilters": [{"principal": "role:keeper", "where": "BED = 'NORTH'"}],
        },
    )
    resources = SnowflakeIacPlugin().emit(contract)
    granted = {
        body["account_role_name"]
        for body in resources["snowflake_grant_privileges_to_account_role"].values()
    }
    looked_up = {body["like"] for body in _checks(contract).values()}
    assert granted == looked_up == {"KEEPER", "Seed_Bank"}
    (mask,) = resources["snowflake_masking_policy"].values()
    (row,) = resources["snowflake_row_access_policy"].values()
    assert "IS_ROLE_IN_SESSION('\"Seed_Bank\"')" in mask["body"]
    assert "IS_ROLE_IN_SESSION('\"KEEPER\"')" in row["body"]


@pytest.mark.parametrize(
    ("written", "granted"),
    [('"Mixed"', "Mixed"), ("SHED_LOADER", "SHED_LOADER"), ('"Seed ""Bank"""', 'Seed "Bank"')],
)
def test_a_legacy_grant_role_is_looked_up_as_the_provider_reads_it(
    written: str, granted: str
) -> None:
    """``security.access_control.grants[].role`` is written as given to ``account_role_name``,
    which the provider reads with its quotes off and its case kept: the check looks for that."""
    contract = _contract(legacy=[{"role": written, "privilege": "USAGE"}])
    assert _looked_up(contract) == [granted]


@pytest.mark.parametrize("role", ["x²", "Résumé", "١٢", "A B", "A_B"])
def test_a_data_source_name_holds_only_what_opentofu_allows(role: str) -> None:
    """``²`` is a digit to Python and not to OpenTofu: a name is ASCII letters, digits and
    ``_``, with a digest of the role whenever folding changed it."""
    contract = _contract(grants=[{"principal": f'role:"{role}"', "permissions": ["read"]}])
    (key,) = _checks(contract)
    assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key), key


def test_two_roles_that_fold_alike_get_two_data_sources() -> None:
    contract = _contract(
        grants=[
            {"principal": 'role:"A B"', "permissions": ["read"]},
            {"principal": "role:A_B", "permissions": ["read"]},
            {"principal": 'role:"A²"', "permissions": ["read"]},
            {"principal": 'role:"A³"', "permissions": ["read"]},
        ]
    )
    assert len(_checks(contract)) == 4


def test_a_role_named_like_another_roles_folded_name_gets_its_own_data_source() -> None:
    folded = sg._role_check_key("garden_plots", "A B")[len("garden_plots_role_") :]
    checks = sg.role_checks("garden_plots", ["A B", folded])
    assert sorted(body["like"] for body in checks["snowflake_account_roles"].values()) == sorted(
        ["A B", folded]
    )
