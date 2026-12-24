# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which spellings of a Snowflake account are one account, and which are near misses.

The rules are Snowflake's account identifier rules
(https://docs.snowflake.com/en/user-guide/admin-account-identifier): an organization-account name
(letters and digits in the organization; letters, digits and ``_`` in the account name, which may
be written with ``-`` in the account's URL), or an account locator with a region and a cloud.
Case does not matter. Each row of the tables below pins one rule; the near misses must not match.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac import build_module, runner
from fluid_build.iac.providers import snowflake_account as acct
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_TOFU = runner.tofu_path()
_needs_tofu = pytest.mark.skipif(_TOFU is None, reason="the `tofu` binary is not on PATH")


@pytest.fixture(autouse=True)
def _no_profile_of_this_machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A check given no ``SNOWFLAKE_CONFIG_PATH`` reads ``~/.snowflake/config``: not this machine's."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _contract(account: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": "SHELF_DB",
                        "schema": "LENDING",
                        "table": "LOANS",
                        "account": account,
                    },
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
            }
        ],
    }


@pytest.mark.parametrize(
    "written, parsed",
    [
        # organization-account names
        ("shelforg-main", acct.Account("org", org="shelforg", name="main")),
        ("SHELFORG-Main", acct.Account("org", org="shelforg", name="main")),
        ("shelforg-main_acct", acct.Account("org", org="shelforg", name="main_acct")),
        ("shelforg-main-acct", acct.Account("org", org="shelforg", name="main_acct")),
        ("shelforg-main.privatelink", acct.Account("org", org="shelforg", name="main")),
        ("shelforg-main.snowflakecomputing.com", acct.Account("org", org="shelforg", name="main")),
        # a segment after the name is no part of it, as the connector reads the host
        ("shelforg-main.aws", acct.Account("org", org="shelforg", name="main")),
        ("shelforg-main.eu-central-1", acct.Account("org", org="shelforg", name="main")),
        (
            "https://shelforg-main-acct.snowflakecomputing.com/",
            acct.Account("org", org="shelforg", name="main_acct"),
        ),
        # locators
        ("xy12345", acct.Account("locator", locator="xy12345")),
        ("XY12345", acct.Account("locator", locator="xy12345")),
        ("xy12345.snowflakecomputing.com", acct.Account("locator", locator="xy12345")),
        (
            "xy12345.eu-central-1",
            acct.Account("locator", locator="xy12345", region="eu-central-1"),
        ),
        (
            "xy12345.us-east-2.aws",
            acct.Account("locator", locator="xy12345", region="us-east-2", cloud="aws"),
        ),
        (
            "xy12345.west-europe.azure",
            acct.Account("locator", locator="xy12345", region="west-europe", cloud="azure"),
        ),
        (
            "xy12345.us-central1.gcp.snowflakecomputing.com",
            acct.Account("locator", locator="xy12345", region="us-central1", cloud="gcp"),
        ),
    ],
)
def test_each_spelling_reads_as_one_account(written: str, parsed: acct.Account) -> None:
    assert acct.parse_account(written) == parsed


@pytest.mark.parametrize(
    "region, cloud, region_id",
    [
        ("us-east-2", "aws", "AWS_US_EAST_2"),
        ("eu-central-1", "", "AWS_EU_CENTRAL_1"),
        ("west-europe", "azure", "AZURE_WESTEUROPE"),
        ("us-central1", "gcp", "GCP_US_CENTRAL1"),
        ("europe-west2", "gcp", "GCP_EUROPE_WEST2"),
        ("", "", ""),
    ],
)
def test_the_cloud_segment_picks_the_cloud_of_the_region(
    region: str, cloud: str, region_id: str
) -> None:
    assert acct.Account("locator", locator="xy12345", region=region, cloud=cloud).region_id() == (
        region_id
    )


@pytest.mark.parametrize(
    "written",
    [
        "shel-forg-main",  # a hyphen inside the organization: the organization is `shel`
    ],
)
def test_a_hyphen_moved_between_the_parts_is_another_account(written: str) -> None:
    other = acct.parse_account("shelforg-main")
    assert acct.parse_account(written) != other


@pytest.mark.parametrize(
    "written, why",
    [
        ("sh_elforg-main", "organization"),  # an organization holds no underscore
        ("1shelforg-main", "organization"),  # starts with a letter
        ("shelforg-1main", "account name"),  # an account name starts with a letter
        ("xy_12345", "locator"),  # a locator is letters and digits
        ("xy12345.not_a_region", "region"),
        ("xy12345.eu-central-1.us-east-2", "one region"),
        ("xy12345.aws", "cloud with no region"),
        ("xy12345.cn-northwest-1.aws.snowflakecomputing.cn", "the China domain"),
        ("qr98765.eu", "multi-region"),
        ("xy 12345", "space"),
        ("a/b/c", "path"),
        ("privatelink#{{}}", "nothing left of the host"),
        ("", "blank"),
        ("   ", "blank"),
    ],
)
def test_a_form_nobody_reads_is_refused(written: str, why: str) -> None:
    with pytest.raises(ValueError) as caught:
        acct.parse_account(written)
    assert written.strip() == "" or written not in str(caught.value)
    findings = acct.account_findings(_contract(written)) if written.strip() else []
    if written.strip():
        assert [f.kind for f in findings] == ["snowflake-account"], why
        assert written not in str(findings[0])


@pytest.mark.parametrize(
    "declared, name, same",
    [
        ("shelforg-main", ("shelforg", "main"), True),
        ("SHELFORG-MAIN", ("shelforg", "main"), True),
        ("shelforg-main", ("ShelfOrg", "MAIN"), True),
        ("shelforg-main_acct", ("shelforg", "main_acct"), True),
        ("shelforg-main_acct", ("shelforg", "main-acct"), True),
        ("shelforg-main-acct", ("shelforg", "main_acct"), True),
        ("shelforg-main.snowflakecomputing.com", ("shelforg", "main"), True),
        ("app-shelforg-main", ("shelforg", "main"), True),
        # near misses
        ("shelforg-main", ("shelforg", "main2"), False),
        ("shelforg-main", ("shelforg", "mai"), False),
        ("shelforg-main", ("shelforg2", "main"), False),
        ("shelforg-main", ("shelf", "orgmain"), False),
        ("shelforg-main", ("main", "shelforg"), False),
        ("shelforg-main_acct", ("shelforg", "mainacct"), False),
        ("shelforg-main_acct", ("shelforg", "acct_main"), False),
        ("shelforg-main", ("shelforg", ""), False),
    ],
)
def test_an_organization_account_name_equals_only_its_own_spellings(
    declared: str, name: tuple, same: bool
) -> None:
    plugin = SnowflakeIacPlugin()
    env = {"SNOWFLAKE_ORGANIZATION_NAME": name[0], "SNOWFLAKE_ACCOUNT_NAME": name[1]}
    contract = _contract(declared)
    if same:
        assert plugin.check_session(contract, env) == []
    elif not name[1]:
        # no account name: the provider is given none, so nothing can be compared
        not_compared = plugin.check_session(
            contract, {**env, "SNOWFLAKE_CONFIG_PATH": "/nonexistent"}
        )
        assert len(not_compared) == 1
    else:
        from fluid_build.iac.base import UnsupportedBindingError

        with pytest.raises(UnsupportedBindingError):
            plugin.check_session(contract, env)


# --- the profile the provider reads -----------------------------------------------------------


def _profile(tmp_path: Path, text: str, mode: int = 0o600) -> Dict[str, str]:
    path = tmp_path / "config"
    path.write_text(text)
    path.chmod(mode)
    return {"SNOWFLAKE_CONFIG_PATH": str(path)}


_NEW = "[default]\norganization_name = 'shelforg'\naccount_name = 'main'\nuser = 'reader'\n"


def test_the_profile_gives_the_name_the_environment_leaves_out(tmp_path: Path) -> None:
    env = _profile(tmp_path, _NEW)
    assert acct.profile_name(env) == ("shelforg", "main")
    assert acct.session_name(env) == acct.Account("org", org="shelforg", name="main")
    assert SnowflakeIacPlugin().check_session(_contract("shelforg-main"), env) == []
    from fluid_build.iac.base import UnsupportedBindingError

    with pytest.raises(UnsupportedBindingError):
        SnowflakeIacPlugin().check_session(_contract("shelforg-other"), env)


def test_the_environment_wins_over_the_profile_field_by_field(tmp_path: Path) -> None:
    env = {**_profile(tmp_path, _NEW), "SNOWFLAKE_ACCOUNT_NAME": "other"}
    assert acct.session_name(env) == acct.Account("org", org="shelforg", name="other")


def test_a_named_profile_and_the_legacy_keys(tmp_path: Path) -> None:
    text = "[default]\norganizationname='a'\naccountname='b'\n[prod]\norganizationname='shelforg'\naccountname='main'\n"
    env = {**_profile(tmp_path, text), "SNOWFLAKE_PROFILE": "prod"}
    assert acct.profile_name(env) == ("shelforg", "main")
    assert acct.profile_name({**env, "SNOWFLAKE_PROFILE": "missing"}) is None


@pytest.mark.parametrize(
    "text, mode",
    [
        (_NEW, 0o644),  # readable by group and others: the provider refuses it too
        ("not = [toml", 0o600),
        ("[default]\norganization_name = 'shelforg'\n", 0o600),  # no account name
        ("[default]\norganization_name = 3\naccount_name = 4\n", 0o600),
        ("x" * 1_100_000, 0o600),  # too large to read
    ],
    ids=["open-permissions", "not-toml", "no-pair", "not-text", "too-large"],
)
@pytest.mark.skipif(os.name == "nt", reason="permission bits")
def test_a_profile_that_cannot_be_read_safely_gives_no_name(
    tmp_path: Path, text: str, mode: int
) -> None:
    env = _profile(tmp_path, text, mode)
    assert acct.profile_name(env) is None
    assert acct.session_name(env) is None
    assert len(SnowflakeIacPlugin().check_session(_contract("shelforg-main"), env)) == 1


def test_a_missing_profile_file_gives_no_name(tmp_path: Path) -> None:
    assert acct.profile_name({"SNOWFLAKE_CONFIG_PATH": str(tmp_path / "none")}) is None


def test_the_profile_values_never_reach_a_refusal(tmp_path: Path) -> None:
    from fluid_build.iac.base import UnsupportedBindingError

    env = _profile(tmp_path, _NEW.replace("'main'", "'zzqqmain'"))
    with pytest.raises(UnsupportedBindingError) as caught:
        SnowflakeIacPlugin().check_session(_contract("shelforg-main"), env)
    text = str(caught.value) + " ".join(caught.value.remediation)
    assert "zzqqmain" not in text and "shelforg" not in text and "reader" not in text


# --- the locator check, as OpenTofu evaluates it ----------------------------------------------


def _evaluate(expression: str, workdir: Path) -> Any:
    assert _TOFU is not None
    (workdir / "main.tf.json").write_text(
        json.dumps({"output": {"value": {"value": "${" + expression + "}"}}})
    )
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


def _condition(account: str) -> str:
    document = json.loads(build_module(SnowflakeIacPlugin(), _contract(account)))
    (body,) = document["data"]["snowflake_current_account"].values()
    (check,) = body["lifecycle"]["postcondition"]
    expression = check["condition"]
    assert expression.startswith("${") and expression.endswith("}")
    return expression[2:-1]


_ROWS = [
    # (declared, live CURRENT_ACCOUNT(), live CURRENT_REGION(), same account)
    ("xy12345", "XY12345", "AWS_US_WEST_2", True),
    ("xy12345", "XY12345", "AZURE_WESTEUROPE", True),  # no region declared: locator only
    ("XY12345", "xy12345", "AWS_US_WEST_2", True),
    ("xy12345.snowflakecomputing.com", "XY12345", "AWS_US_WEST_2", True),
    ("xy12345", "XY12346", "AWS_US_WEST_2", False),
    ("xy12345", "XY1234", "AWS_US_WEST_2", False),
    ("xy12345", "AXY12345", "AWS_US_WEST_2", False),
    ("xy12345", "XY123450", "AWS_US_WEST_2", False),
    ("xy12345.eu-central-1", "XY12345", "AWS_EU_CENTRAL_1", True),
    ("xy12345.eu-central-1", "XY12345", "PUBLIC.AWS_EU_CENTRAL_1", True),
    ("xy12345.eu-central-1", "XY12345", "AWS_EU_CENTRAL_2", False),
    ("xy12345.eu-central-1", "XY12345", "AZURE_EU_CENTRAL_1", False),
    ("xy12345.eu-central-1", "XY12346", "AWS_EU_CENTRAL_1", False),
    ("xy12345.us-east-2.aws", "XY12345", "AWS_US_EAST_2", True),
    ("xy12345.us-east-2.aws", "XY12345", "AWS_US_EAST_1", False),
    ("xy12345.us-east-2.aws", "XY12345", "AZURE_EASTUS2", False),
    ("xy12345.west-europe.azure", "XY12345", "AZURE_WESTEUROPE", True),
    ("xy12345.west-europe.azure", "XY12345", "AWS_WEST_EUROPE", False),
    ("xy12345.west-europe.azure", "XY12345", "AZURE_NORTHEUROPE", False),
    ("xy12345.us-central1.gcp", "XY12345", "GCP_US_CENTRAL1", True),
    ("xy12345.us-central1.gcp", "XY12345", "GCP_US_EAST4", False),
    ("xy12345.europe-west2.gcp", "XY12345", "GCP_EUROPE_WEST2", True),
    ("xy12345.us-gov-west-1.aws", "XY12345", "AWS_US_GOV_WEST_1_FHPLUS", True),
    ("xy12345.us-gov-west-1.aws", "XY12345", "AWS_US_GOV_WEST_1", True),
]


@_needs_tofu
@pytest.mark.parametrize("declared, live_account, live_region, same", _ROWS)
def test_the_locator_condition_holds_only_for_the_declared_account(
    declared: str, live_account: str, live_region: str, same: bool, tmp_path: Path
) -> None:
    expression = (
        _condition(declared)
        .replace("self.account", json.dumps(live_account))
        .replace("self.region", json.dumps(live_region))
    )
    assert _evaluate(expression, tmp_path) is same


def test_the_check_holds_no_account_text() -> None:
    """The data source and its checks hold no text of the declared account (the table comment
    the module writes carries the rendered contract, as it does every field)."""
    for declared in ("xy12345.us-east-2.aws", "xy12345"):
        document = json.loads(build_module(SnowflakeIacPlugin(), _contract(declared)))
        data = json.dumps(document["data"]).lower()
        assert "xy12345" not in data
        assert "us-east-2" not in data and "us_east_2" not in data


@pytest.mark.parametrize("kind", ["no-home-for-user", "a-directory"])
def test_a_profile_path_that_cannot_be_read_gives_no_name_and_raises_nothing(
    kind: str, tmp_path: Path
) -> None:
    path = "~nosuchuser_zz9/cfg" if kind == "no-home-for-user" else str(tmp_path)
    env = {"SNOWFLAKE_CONFIG_PATH": path}
    assert acct.profile_name(env) is None
    not_compared = SnowflakeIacPlugin().check_session(_contract("shelforg-main"), env)
    assert len(not_compared) == 1


def test_a_profile_nested_too_deep_for_the_parser_gives_no_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10 reads the profile with tomli
        tomllib = pytest.importorskip("tomli")

    def too_deep(_handle: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(tomllib, "load", too_deep)
    env = _profile(tmp_path, _NEW)
    assert acct.profile_name(env) is None
    assert len(SnowflakeIacPlugin().check_session(_contract("shelforg-main"), env)) == 1


def test_a_legacy_expose_location_names_the_account_too() -> None:
    contract = _contract("xy12345")
    expose = contract["exposes"][0]
    expose["location"] = {"account": "zz99999"}
    expose["binding"]["location"] = {}  # empty: the connector reads the expose's own
    assert [account for _label, account in acct.declared_accounts(contract)] == ["zz99999"]


def _iceberg(catalog: str, **location: Any) -> Dict[str, Any]:
    contract = _contract("123456789012")
    binding = contract["exposes"][0]["binding"]
    binding["format"] = "iceberg"
    binding["location"].update({"catalog": catalog, **location})
    return contract


@pytest.mark.parametrize("catalog", ["glue", "rest", "lakekeeper"])
def test_an_iceberg_binding_outside_snowflakes_catalog_names_no_snowflake_account(
    catalog: str,
) -> None:
    assert list(acct.declared_accounts(_iceberg(catalog))) == []


def test_the_properties_of_such_a_binding_still_name_the_account() -> None:
    contract = _iceberg("glue")
    contract["exposes"][0]["binding"]["properties"] = {"account": "xy12345"}
    assert [label for label, _ in acct.declared_accounts(contract)] == [
        "exposes[loans].binding.properties.account"
    ]


def test_one_locator_in_two_regions_is_two_accounts_and_a_bare_one_fits_either() -> None:
    def two(first: str, second: str) -> Any:
        contract = _contract(first)
        contract["exposes"].append(_contract(second)["exposes"][0])
        contract["exposes"][1]["exposeId"] = "fines"
        return acct.account_findings(contract)

    assert len(two("xy12345.eu-central-1", "xy12345.us-east-1")) == 1
    assert two("xy12345.us-east-2.aws", "xy12345.us-east-2") == []
    assert two("xy12345", "xy12345.eu-central-1") == []
    assert len(two("xy12345.west-europe.azure", "xy12345.west-europe.gcp")) == 1


@pytest.mark.parametrize(
    "org, name, expected",
    [
        ("shelforg", "main", acct.Account("org", org="shelforg", name="main")),
        ("ShelfOrg", "MAIN-Acct", acct.Account("org", org="shelforg", name="main_acct")),
        ("shelforg", "main.privatelink", acct.Account("org", org="shelforg", name="main")),
        # the provider joins the two fields as they are: an app- prefix is part of the organization
        ("app", "shelforg-main", acct.Account("org", org="app", name="shelforg_main")),
        # a locator the overlay cut at its first hyphen, a dotted organization, and unreadable names
        ("xy12345.eu", "central-1", None),
        ("xy12345.eu", "central-2.aws", None),
        ("shelforg", "", None),
        ("shelforg", "1main", None),
        ("sh_elforg", "main", None),
    ],
)
def test_the_pair_the_provider_is_given_reads_as_one_organization_account_name(
    org: str, name: str, expected: Any
) -> None:
    assert acct._pair_account(org, name) == expected


def test_a_glue_binding_keeps_its_catalog_in_the_location_the_account_is_read_from() -> None:
    contract = _contract("123456789012")
    expose = contract["exposes"][0]
    expose["location"] = {"account": "123456789012", "catalog": "glue"}
    expose["binding"]["location"] = {}
    expose["binding"]["format"] = "iceberg"
    assert list(acct.declared_accounts(contract)) == []
