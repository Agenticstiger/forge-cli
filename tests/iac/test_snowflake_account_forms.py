# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``SNOWFLAKE_ACCOUNT`` forms the OpenTofu provider overlay splits.

The provider joins the organisation and the account name back with ``-``, so
the split must be lossless: organisation and name rejoined are the account as
typed, minus any host part. A locator with its region and cloud keeps its
cloud suffix.
"""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

import pytest

from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin


@pytest.fixture(autouse=True)
def _no_project_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.credentials import dotenv_store

    monkeypatch.setattr(dotenv_store, "project_endpoint_in_effect", lambda *a, **k: False)


def _overlay(**env: str) -> Dict[str, str]:
    return SnowflakeIacPlugin().credential_env(env)


ACCOUNTS: Dict[str, Optional[Tuple[str, str]]] = {
    "org-acct": ("org", "acct"),
    "org-acct.snowflakecomputing.com": ("org", "acct"),
    "ORG-ACCT.SnowflakeComputing.com": ("ORG", "ACCT"),
    "org-acct.privatelink.snowflakecomputing.com": ("org", "acct.privatelink"),
    "org-acct.privatelink": ("org", "acct.privatelink"),
    "xy12345.eu-central-1": ("xy12345.eu", "central-1"),
    "xy12345.eu-central-2.aws": ("xy12345.eu", "central-2.aws"),
    "xy12345.west-europe.azure": ("xy12345.west", "europe.azure"),
    "xy12345.us-central1.gcp": ("xy12345.us", "central1.gcp"),
    "xy12345.us-east-1.snowflakecomputing.com": ("xy12345.us", "east-1"),
    "xy12345.eu-central-2.aws.snowflakecomputing.com": ("xy12345.eu", "central-2.aws"),
    "my-org-my-account": ("my", "org-my-account"),
    "  garden-library  ": ("garden", "library"),
    "xy12345": None,
    "": None,
    "   ": None,
}


@pytest.mark.parametrize("account", list(ACCOUNTS))
def test_the_account_splits_as_listed(account: str) -> None:
    overlay = _overlay(SNOWFLAKE_ACCOUNT=account)

    expected = ACCOUNTS[account]
    if expected is None:
        assert "SNOWFLAKE_ORGANIZATION_NAME" not in overlay
        assert "SNOWFLAKE_ACCOUNT_NAME" not in overlay
        assert "SNOWFLAKE_ACCOUNT" not in overlay
        return
    assert (overlay["SNOWFLAKE_ORGANIZATION_NAME"], overlay["SNOWFLAKE_ACCOUNT_NAME"]) == expected
    assert overlay["SNOWFLAKE_ACCOUNT"] == ""


@pytest.mark.parametrize("account", [a for a, split in ACCOUNTS.items() if split])
def test_organisation_and_name_rejoin_to_the_account_without_its_host(account: str) -> None:
    overlay = _overlay(SNOWFLAKE_ACCOUNT=account)

    typed = account.strip()
    host = re.search(r"\.snowflakecomputing\.", typed, re.IGNORECASE)
    wanted = typed[: host.start()] if host else typed
    rejoined = f"{overlay['SNOWFLAKE_ORGANIZATION_NAME']}-{overlay['SNOWFLAKE_ACCOUNT_NAME']}"
    assert rejoined == wanted


def test_a_bare_locator_keeps_the_legacy_variable() -> None:
    assert _overlay(SNOWFLAKE_ACCOUNT="xy12345") == {}


@pytest.mark.parametrize("account", ["xy12345.eu-central-2.aws", "xy12345", "org-acct", "garden"])
def test_both_v2_variables_win_whatever_the_legacy_form(account: str) -> None:
    overlay = _overlay(
        SNOWFLAKE_ACCOUNT=account,
        SNOWFLAKE_ORGANIZATION_NAME="garden",
        SNOWFLAKE_ACCOUNT_NAME="library",
    )

    assert overlay["SNOWFLAKE_ACCOUNT"] == ""


def test_one_v2_variable_set_the_other_is_derived_and_the_set_one_kept() -> None:
    overlay = _overlay(SNOWFLAKE_ACCOUNT="garden-library", SNOWFLAKE_ORGANIZATION_NAME="gym")

    assert overlay["SNOWFLAKE_ACCOUNT_NAME"] == "library"
    assert "SNOWFLAKE_ORGANIZATION_NAME" not in overlay
    assert overlay["SNOWFLAKE_ACCOUNT"] == ""

    overlay = _overlay(SNOWFLAKE_ACCOUNT="garden-library", SNOWFLAKE_ACCOUNT_NAME="gym")

    assert overlay["SNOWFLAKE_ORGANIZATION_NAME"] == "garden"
    assert "SNOWFLAKE_ACCOUNT_NAME" not in overlay
