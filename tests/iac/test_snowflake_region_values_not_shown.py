# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake region filled in from the environment is never shown by the region check.

``binding.location.region`` may be written as ``{{ env.NAME }}``. ``fluid validate`` reads the
contract as written; ``fluid apply`` and ``fluid generate iac`` fill the placeholders in before
the emitter reads the contract, so the emitter cannot tell a value from the environment from
one written in the contract. The region check used to quote the region it was given: in the
refusal of a value that is no region name, in the module's condition and in its message, which
``tofu`` prints when the check fails. A variable that held anything but a region then showed
its value in the command's output, and in the module's check.

Now a region is shown only where it is safe: ``fluid validate`` shows the region as written;
the emitter, the module's check, the plan's message and its notes show a region only in its
canonical spelling, when the region tables know it (a region name, whatever its source). Any
other region is compared by the SHA-256 digests of its ids and named by its field. A placeholder
whose variable name reads as a secret's is never filled in, and both ``fluid validate`` and the
emitter refuse it by its placeholder. (The table COMMENT carries the rendered contract, as it
does every field; these tests are about the region check.)
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Mapping, Optional

import pytest

from fluid_build.cli._common import resolve_env_templates_in_contract
from fluid_build.iac import build_module
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin, validate_snowflake_column_types
from fluid_build.iac.providers.snowflake_region import (
    explain_region_failure,
    is_known_region,
    names_a_secret,
    region_notices,
)
from fluid_build.policy.sovereignty import region_jurisdiction_map, snowflake_region_code

pytestmark = [pytest.mark.unit, pytest.mark.provider]

#: What a variable might hold by mistake: no region name, and a value that reads as one.
_TOKEN = "shelf_token_value_0123456789"
_UNKNOWN_REGION = "shelfregionnine"


def _expose(expose_id: str, region: Optional[Any], table: str = "LOANS") -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": table}
    if region is not None:
        location["region"] = region
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": "snowflake", "format": "snowflake_table", "location": location},
        "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
    }


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "exposes": list(exposes),
    }


def _rendered(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """``contract`` as ``fluid apply`` and ``fluid generate iac`` hand it to the emitter."""
    return resolve_env_templates_in_contract(json.loads(json.dumps(contract)))


def _refusal(contract: Mapping[str, Any]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        build_module(SnowflakeIacPlugin(), contract)
    return caught.value


def _text(refusal: UnsupportedBindingError) -> str:
    return " ".join([str(refusal), *refusal.remediation])


def _check(contract: Mapping[str, Any]) -> Dict[str, Any]:
    document = json.loads(build_module(SnowflakeIacPlugin(), contract))
    (body,) = document["data"]["snowflake_current_account"].values()
    (check,) = body["lifecycle"]["postcondition"]
    return check


# --- fluid validate reads the contract as written ---------------------------------------------


def test_validate_never_fills_a_region_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHELF_REGION", _TOKEN)
    errors, warnings = validate_snowflake_column_types(
        _contract(_expose("loans", "{{ env.SHELF_REGION }}"))
    )
    assert not any("region" in line for line in errors + warnings), errors + warnings
    assert _TOKEN not in json.dumps(errors + warnings)


@pytest.mark.parametrize(
    "region", ["{{ env.SHELF_TOKEN }}", "{{ env.SNOWFLAKE_PASSWORD }}", "{{env.SHELF_API_KEY}}"]
)
def test_validate_refuses_a_region_whose_variable_reads_as_a_secret(
    region: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHELF_TOKEN", _TOKEN)
    errors, _warnings = validate_snowflake_column_types(_contract(_expose("loans", region)))
    (error,) = [line for line in errors if "binding.location.region" in line]
    assert "reads as a secret" in error
    assert "{{ env." in error
    assert _TOKEN not in error


def test_validate_shows_a_region_as_written() -> None:
    errors, _warnings = validate_snowflake_column_types(_contract(_expose("loans", "eu central")))
    assert any("'eu central'" in line for line in errors), errors


# --- the emitter reads the contract filled in -------------------------------------------------


@pytest.mark.parametrize("value", [_TOKEN, "EU", "AWS-EU-CENTRAL-1", "shelf region"])
def test_the_emitter_refuses_a_filled_in_region_without_showing_it(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHELF_REGION", value)
    refusal = _refusal(_rendered(_contract(_expose("loans", "{{ env.SHELF_REGION }}"))))
    text = _text(refusal)
    # A short value can occur in the message's own words (EU in AWS_EU_CENTRAL_1): its quoted
    # form cannot.
    assert repr(value) not in text
    if len(value) > 4:
        assert value not in text
    assert "exposes[loans].binding.location.region" in text
    assert "fluid validate shows it as written" in text


def test_the_emitter_refuses_a_region_whose_variable_reads_as_a_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rendering leaves such a placeholder as written; the emitter names it, never its value."""
    monkeypatch.setenv("SHELF_TOKEN", _TOKEN)
    rendered = _rendered(_contract(_expose("loans", "{{ env.SHELF_TOKEN }}")))
    text = _text(_refusal(rendered))
    assert "{{ env.SHELF_TOKEN }}" in text
    assert "reads as a secret" in text
    assert _TOKEN not in text


def test_a_refusal_names_the_placeholders_left_and_no_part_filled_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHELF_PREFIX", _UNKNOWN_REGION)
    monkeypatch.setenv("SHELF_TOKEN", _TOKEN)
    rendered = _rendered(_contract(_expose("loans", "{{ env.SHELF_PREFIX }}{{ env.SHELF_TOKEN }}")))
    text = _text(_refusal(rendered))
    assert "{{ env.SHELF_TOKEN }}" in text
    assert _UNKNOWN_REGION not in text and _TOKEN not in text


def test_a_region_left_unfilled_is_named_by_its_placeholder_only() -> None:
    contract = _contract(_expose("loans", "{{ env.SHELF_REGION }}-x"))
    text = _text(_refusal(contract))
    assert "{{ env.SHELF_REGION }}" in text
    assert "-x" not in text


def test_a_filled_in_region_the_tables_do_not_know_is_compared_by_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHELF_REGION", _UNKNOWN_REGION)
    contract = _rendered(_contract(_expose("loans", "{{ env.SHELF_REGION }}")))
    module = build_module(SnowflakeIacPlugin(), contract)
    (body,) = json.loads(module)["data"]["snowflake_current_account"].values()
    data_block = json.dumps(body)
    assert _UNKNOWN_REGION not in data_block and _UNKNOWN_REGION.upper() not in data_block
    (check,) = body["lifecycle"]["postcondition"]
    assert "sha256(" in check["condition"]
    for cloud in ("AWS", "AZURE", "GCP"):
        digest = hashlib.sha256(f"{cloud}_{_UNKNOWN_REGION.upper()}".encode()).hexdigest()
        assert digest in check["condition"]
    assert "${self.region}" in check["error_message"]
    assert "region tables do not know" in check["error_message"]


@pytest.mark.parametrize(
    "region, shown",
    [
        ("eu-central-2", "eu-central-2"),
        ("AWS_EU_CENTRAL_2", "AWS_EU_CENTRAL_2"),
        ("PUBLIC.aws_eu_central_2", "AWS_EU_CENTRAL_2"),
        ("AWS_US_GOV_WEST_1_FHPLUS", "AWS_US_GOV_WEST_1_FHPLUS"),
    ],
)
def test_a_region_the_tables_know_is_named_in_its_canonical_spelling(
    region: str, shown: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHELF_REGION", region)
    check = _check(_rendered(_contract(_expose("loans", "{{ env.SHELF_REGION }}"))))
    assert check["condition"].startswith("${can(regex(")
    assert f"binding.location.region {shown}," in check["error_message"]


def test_a_region_group_is_never_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The group before a region id is any text: only the region id is a region name."""
    monkeypatch.setenv("SHELF_REGION", "zq7kx9token42.AWS_EU_CENTRAL_1")
    contract = _rendered(
        _contract(
            _expose("loans", "{{ env.SHELF_REGION }}"),
            _expose("returns", "eu-west-1", table="RETURNS"),
        )
    )
    text = _text(_refusal(contract))
    assert "AWS_EU_CENTRAL_1" in text
    assert "zq7kx9token42" not in text.lower()


@pytest.mark.parametrize("region", ["AWS_EU_CENTRAL_1_ZQTOKEN", "AWS_EU_CENTRAL_1_FHPLUS_X"])
def test_letters_after_a_region_that_snowflake_does_not_write_are_not_shown(
    region: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHELF_REGION", region)
    check = _check(_rendered(_contract(_expose("loans", "{{ env.SHELF_REGION }}"))))
    assert not is_known_region(region)
    assert "sha256(" in check["condition"]
    assert "ZQTOKEN" not in json.dumps(check) and "FHPLUS_X" not in json.dumps(check)


def test_the_digest_check_fails_rather_than_errs_on_a_region_not_reported() -> None:
    check = _check(_contract(_expose("loans", "AZURE_SHELFREGION")))
    assert check["condition"].startswith("${try(") and check["condition"].endswith(", false)}")


def test_two_regions_are_refused_naming_only_the_known_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHELF_REGION", _UNKNOWN_REGION)
    contract = _rendered(
        _contract(
            _expose("loans", "eu-central-2"),
            _expose("returns", "{{ env.SHELF_REGION }}", table="RETURNS"),
        )
    )
    text = _text(_refusal(contract))
    assert "different regions" in text
    assert "eu-central-2" in text
    assert _UNKNOWN_REGION not in text and _UNKNOWN_REGION.upper() not in text


# --- the plan's message and notes -------------------------------------------------------------


def _plan_output(check: Mapping[str, Any], account: str) -> str:
    """The plan's error as ``tofu plan -json`` reports a failed check: its message filled in."""
    message = check["error_message"].replace("${self.region}", account)
    return json.dumps(
        {
            "@level": "error",
            "diagnostic": {"summary": "Resource postcondition failed", "detail": message},
        }
    )


def test_the_plan_message_for_a_region_the_tables_do_not_know_names_no_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHELF_REGION", _UNKNOWN_REGION)
    check = _check(_rendered(_contract(_expose("loans", "{{ env.SHELF_REGION }}"))))
    refusal = explain_region_failure(_plan_output(check, "PUBLIC.AWS_EU_CENTRAL_2"))
    assert refusal is not None
    text = _text(refusal)
    assert _UNKNOWN_REGION not in text and _UNKNOWN_REGION.upper() not in text
    assert "account is in PUBLIC.AWS_EU_CENTRAL_2 (eu-central-2)." in str(refusal)
    assert "region tables do not know" in str(refusal)
    assert "the declared region" in " ".join(refusal.remediation)
    assert "\n" not in str(refusal)


def test_the_plan_message_for_a_known_region_still_names_it() -> None:
    check = _check(_contract(_expose("loans", "eu-west-1")))
    refusal = explain_region_failure(_plan_output(check, "AWS_EU_CENTRAL_2"))
    assert refusal is not None
    assert "binding.location.region eu-west-1," in str(refusal)
    assert any("eu-west-1" in line for line in refusal.remediation)


def test_a_cut_off_message_for_an_unknown_region_is_still_explained() -> None:
    output = (
        "The contract declares binding.location.region (a region the region tables do not "
        "know, not written in this module), but the Snowflake acc"
    )
    refusal = explain_region_failure(output)
    assert refusal is not None
    assert "does not show" in str(refusal)


def test_a_region_the_tables_do_not_know_is_a_plan_note_naming_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHELF_REGION", _UNKNOWN_REGION)
    contract = _rendered(_contract(_expose("loans", "{{ env.SHELF_REGION }}")))
    notes = SnowflakeIacPlugin().plan_notices(contract)
    (note,) = [line for line in notes if "binding.location.region" in line]
    assert note.startswith("exposes[loans].binding.location.region names a region")
    assert _UNKNOWN_REGION not in note


def test_a_region_the_tables_know_draws_no_plan_note() -> None:
    assert region_notices(_contract(_expose("loans", "AZURE_ITALYNORTH"))) == []
    assert region_notices(_contract(_expose("loans", "{{ env.SHELF_REGION }}"))) == []


def test_a_region_the_tables_do_not_know_is_no_validate_warning() -> None:
    """``fluid validate --strict`` and ``fluid ship`` fail on a warning: an unknown region is a
    plan note instead, and the plan still compares it with the account's region."""
    _errors, warnings = validate_snowflake_column_types(_contract(_expose("loans", "aws_x")))
    assert not any("region" in line for line in warnings), warnings


# --- the region tables --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "region, jurisdiction",
    [
        ("AZURE_USGOVVIRGINIA", "US-GOV"),
        ("AZURE_USGOVARIZONA", "US-GOV"),
        ("AZURE_QATARCENTRAL", "QA"),
        ("qatarcentral", "QA"),
        ("AZURE_ITALYNORTH", "EU"),
        ("AZURE_POLANDCENTRAL", "EU"),
        ("AZURE_SPAINCENTRAL", "EU"),
    ],
)
def test_the_region_tables_know_the_snowflake_regions_they_lacked(
    region: str, jurisdiction: str
) -> None:
    code = str(snowflake_region_code(region)).lower()
    assert region_jurisdiction_map()[code] == jurisdiction
    assert is_known_region(region)


@pytest.mark.parametrize(
    "text, secret",
    [
        ("{{ env.SHELF_TOKEN }}", True),
        ("{{ env.SHELF_REGION }}", False),
        ("{{ env.SHELF_REGION }}{{ env.SNOWFLAKE_PASSWORD }}", True),
        ("eu-central-2", False),
        (12, False),
    ],
)
def test_names_a_secret_reads_each_placeholder(text: Any, secret: bool) -> None:
    assert names_a_secret(text) is secret
