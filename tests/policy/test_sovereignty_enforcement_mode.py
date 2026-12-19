# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""enforcementMode must mean what the schema says it means.

The schema is unambiguous:

    "How sovereignty violations are handled.
     strict = block deployment, advisory = warn, audit = log only."

and of `jurisdiction`:

    "Required legal jurisdiction ... Used to validate binding.location
     matches sovereignty intent."

Neither held. Severity was chosen without consulting the mode — check 1
(deniedRegions) hardcoded "error", check 3 (jurisdiction) hardcoded "warning" —
and `fluid validate` re-derives blocking from the message PREFIX
(cli/validate.py:637-645 routes ❌ to add_error unconditionally). So the mode was
honoured in the returned boolean and contradicted by the prefix the only caller
actually routes on, in both directions at once:

* **strict under-enforced.** A contract declaring `jurisdiction: EU` with every
  expose bound to us-east-1 produced zero error messages and validated clean.
  The field whose entire documented purpose is validating binding.location
  against sovereignty intent could not block anything in any mode.

* **advisory over-enforced.** A denied region under `advisory` emitted an
  ❌-prefixed message, which `fluid validate` promoted to a hard error — the
  opposite of "warn".

These tests pin the schema's wording, not the implementation's habits.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.policy.sovereignty import (
    UNCONSTRAINED_JURISDICTIONS,
    SovereigntyValidator,
    binding_region,
    snowflake_region_code,
    validate_sovereignty,
)

US_REGION = "us-east-1"
EU_REGION = "eu-west-1"


def contract(*, region: str = US_REGION, **sovereignty: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "p",
        "name": "P",
        "metadata": {"owner": {"team": "t"}},
        "sovereignty": sovereignty,
        "exposes": [
            {
                "exposeId": "e",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "athena_table",
                    "location": {"region": region, "database": "d", "table": "t"},
                },
                "contract": {"schema": [{"name": "c", "type": "string"}]},
            }
        ],
    }


def severities(doc: Dict[str, Any]) -> List[str]:
    return [v.severity for v in SovereigntyValidator().validate(doc)[1]]


def cli_prefixes(doc: Dict[str, Any]) -> Dict[str, int]:
    """How `fluid validate` will route the messages: ❌ error, ⚠️ warn, else log."""
    _, messages = validate_sovereignty(doc)
    return {
        "error": sum("❌" in m for m in messages),
        "warning": sum("⚠️" in m for m in messages),
        "info": sum("❌" not in m and "⚠️" not in m for m in messages),
    }


# ---------------------------------------------------------------------------
# strict = block deployment
# ---------------------------------------------------------------------------


def test_strict_jurisdiction_mismatch_blocks() -> None:
    """The headline bug: `strict` + `jurisdiction: EU` + a US binding validated clean."""
    doc = contract(enforcementMode="strict", jurisdiction="EU")
    is_valid, _ = SovereigntyValidator().validate(doc)
    assert is_valid is False, (
        "a strict contract declaring EU jurisdiction, bound entirely to us-east-1, "
        "must not validate — the schema says strict blocks deployment"
    )
    assert cli_prefixes(doc)["error"] >= 1


def test_strict_denied_region_still_blocks() -> None:
    """Regression guard: the one thing that already worked must keep working."""
    doc = contract(enforcementMode="strict", deniedRegions=[US_REGION])
    assert SovereigntyValidator().validate(doc)[0] is False
    assert cli_prefixes(doc)["error"] >= 1


def test_strict_allowed_region_violation_still_blocks() -> None:
    doc = contract(enforcementMode="strict", allowedRegions=[EU_REGION])
    assert SovereigntyValidator().validate(doc)[0] is False


# ---------------------------------------------------------------------------
# advisory = warn (not block, and not error)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sov",
    [
        {"allowedRegions": [EU_REGION]},
        {"jurisdiction": "EU"},
    ],
    ids=["allowed-region", "jurisdiction"],
)
def test_advisory_warns_and_never_errors(sov: Dict[str, Any]) -> None:
    """`fluid validate` must warn, not fail, under advisory.

    The bug was upstream of the CLI: an ❌ prefix on an advisory violation, which
    cli/validate.py promotes to a hard error regardless of mode.
    """
    doc = contract(enforcementMode="advisory", **sov)
    assert SovereigntyValidator().validate(doc)[0] is True
    counts = cli_prefixes(doc)
    assert counts["error"] == 0, (
        "advisory emitted an ❌ message; fluid validate routes that to add_error() "
        "unconditionally, so the build fails on a mode documented as 'warn'"
    )
    assert counts["warning"] >= 1, "advisory must still say something"


# ---------------------------------------------------------------------------
# audit = log only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sov",
    [
        {"allowedRegions": [EU_REGION]},
        {"jurisdiction": "EU"},
    ],
    ids=["allowed-region", "jurisdiction"],
)
def test_audit_logs_only(sov: Dict[str, Any]) -> None:
    doc = contract(enforcementMode="audit", **sov)
    assert SovereigntyValidator().validate(doc)[0] is True
    counts = cli_prefixes(doc)
    assert counts["error"] == 0
    assert (
        counts["warning"] == 0
    ), "audit is documented as 'log only'; a ⚠️ prefix makes it a warning surface"
    assert counts["info"] >= 1, "audit must still record something, or it is a no-op"


# ---------------------------------------------------------------------------
# the boolean must be trustworthy on its own
# ---------------------------------------------------------------------------


def test_is_valid_agrees_with_the_severities_it_returns() -> None:
    """No mode may return is_valid=True alongside an error-severity violation.

    Both existing callers independently re-scan the messages instead of trusting
    the boolean (cli/validate.py:637-648, cli/plan.py:592-601) precisely because
    it could not be trusted. A third caller branching only on is_valid would
    silently under-enforce.
    """
    for mode in ("strict", "advisory", "audit"):
        for sov in (
            {"deniedRegions": [US_REGION]},
            {"jurisdiction": "EU"},
            {"allowedRegions": [EU_REGION]},
        ):
            doc = contract(enforcementMode=mode, **sov)
            is_valid, violations = SovereigntyValidator().validate(doc)
            has_error = any(v.severity == "error" for v in violations)
            assert is_valid is not has_error, (
                f"mode={mode} sov={sov}: is_valid={is_valid} with "
                f"error-severity present={has_error}"
            )


def test_default_mode_is_strict() -> None:
    """An omitted enforcementMode must not silently downgrade enforcement."""
    doc = contract(jurisdiction="EU")
    assert SovereigntyValidator().validate(doc)[0] is False


# ---------------------------------------------------------------------------
# things that must NOT change
# ---------------------------------------------------------------------------


def test_compliant_contract_passes_in_every_mode() -> None:
    for mode in ("strict", "advisory", "audit"):
        doc = contract(region=EU_REGION, enforcementMode=mode, jurisdiction="EU")
        is_valid, violations = SovereigntyValidator().validate(doc)
        assert is_valid is True
        assert [v for v in violations if v.severity == "error"] == []


@pytest.mark.parametrize("jurisdiction", sorted(UNCONSTRAINED_JURISDICTIONS))
def test_catch_all_jurisdiction_is_not_a_violation_anywhere(jurisdiction: str) -> None:
    """Neither catch-all constrains where data may sit, in any mode.

    "Multi-Region" is the one that used to fail. Check 3 compared the pinned
    jurisdiction against the region's by equality and special-cased only
    "Global", so a value meaning "several jurisdictions" could never equal any
    real one. That was invisible while check 3 was hardcoded to "warning";
    once the mode decides severity and strict is the default, it refused every
    region a Multi-Region contract could name.
    """
    for mode in ("strict", "advisory", "audit"):
        doc = contract(enforcementMode=mode, jurisdiction=jurisdiction)
        assert SovereigntyValidator().validate(doc)[0] is True


def test_unknown_region_on_a_cloud_blocks_under_strict() -> None:
    """An unmappable cloud region under a strict jurisdiction is refused.

    This used to be a warning ("cannot tell" is not "violates"), which failed
    open: the GCP table lagged Google by nine regions and the ASIA
    multi-region, so an EU-only strict contract validated and emitted
    me-central2. On an aws / gcp / azure binding strict now refuses a
    jurisdiction it cannot show; advisory still warns.
    """
    doc = contract(region="mars-central-1", enforcementMode="strict", jurisdiction="EU")
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is False
    (finding,) = _jurisdiction_findings(violations)
    assert finding.severity == "error"
    assert "sovereignty.allowedRegions" in (finding.suggestion or "")

    advisory = contract(region="mars-central-1", enforcementMode="advisory", jurisdiction="EU")
    is_valid, violations = SovereigntyValidator().validate(advisory)
    assert is_valid is True
    assert [v.severity for v in _jurisdiction_findings(violations)] == ["warning"]


def _jurisdiction_findings(violations: List[Any]) -> List[Any]:
    """Check 3's findings (check 4 adds its own "no known jurisdiction" warning)."""
    return [v for v in violations if "does not match required jurisdiction" in v.message]


def test_an_unknown_region_named_in_allowed_regions_still_only_warns() -> None:
    """The operator vouched for it: the one way to use a region the table lacks."""
    doc = contract(
        region="mars-central-1",
        enforcementMode="strict",
        jurisdiction="EU",
        allowedRegions=["mars-central-1"],
    )
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is True
    assert [v.severity for v in _jurisdiction_findings(violations)] == ["warning"]


def test_an_unknown_region_off_the_clouds_still_only_warns() -> None:
    """A platform whose region is not a cloud region keeps the warning."""
    doc = contract(region="mars-central-1", enforcementMode="strict", jurisdiction="EU")
    doc["exposes"][0]["binding"]["platform"] = "postgres"
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is True
    assert [v.severity for v in _jurisdiction_findings(violations)] == ["warning"]


def test_explicit_deny_is_an_error_in_every_mode() -> None:
    """The deliberate carve-out, pinned here so it is not "fixed" by accident.

    An entry in deniedRegions is an operator naming a specific prohibition. It
    outranks the mode default, and tests/cli/test_plan_sovereignty_gate.py
    depends on it so `plan` and `validate` agree about the same contract.
    """
    for mode in ("strict", "advisory", "audit"):
        doc = contract(enforcementMode=mode, deniedRegions=[US_REGION])
        assert "error" in severities(doc)
        assert SovereigntyValidator().validate(doc)[0] is False


# ---------------------------------------------------------------------------
# Databricks and Snowflake are region-placed: their residency must not fail open
# ---------------------------------------------------------------------------

#: A table on each region-placed platform these tests cover: its format and location.
PLACED_BINDINGS: Dict[str, Any] = {
    "aws": ("athena_table", {"database": "d", "table": "t"}),
    "databricks": ("delta_table", {"database": "main", "schema": "s", "table": "t"}),
    "snowflake": (
        "snowflake_table",
        {"database": "LIBRARY", "schema": "LENDING", "table": "LOANS"},
    ),
}

PLACED = pytest.mark.parametrize("platform", sorted(PLACED_BINDINGS))


def placed_contract(platform: str, *, region: Any = None, **sovereignty: Any) -> Dict[str, Any]:
    """A contract whose one expose is a table on ``platform``."""
    fmt, location = PLACED_BINDINGS[platform]
    location = dict(location)
    if region is not None:
        location["region"] = region
    doc = contract(**sovereignty)
    doc["exposes"][0]["binding"] = {"platform": platform, "format": fmt, "location": location}
    return doc


@PLACED
def test_a_placed_binding_without_a_region_is_a_check_0_error_under_strict(platform: str) -> None:
    doc = placed_contract(platform, enforcementMode="strict", jurisdiction="EU")
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is False
    assert [v.severity for v in violations] == ["error"]
    assert "declares no region" in violations[0].message
    assert violations[0].expose_id == "e"


@PLACED
def test_a_placed_binding_without_a_region_only_warns_under_advisory(platform: str) -> None:
    doc = placed_contract(platform, enforcementMode="advisory", jurisdiction="EU")
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is True
    assert [v.severity for v in violations] == ["warning"]


@PLACED
def test_a_placed_binding_without_a_sovereignty_block_has_no_violation(platform: str) -> None:
    doc = placed_contract(platform)
    doc.pop("sovereignty")
    assert SovereigntyValidator().validate(doc) == (True, [])


def test_databricks_in_a_denied_region_is_an_error() -> None:
    doc = placed_contract(
        "databricks",
        region="us-west-2",
        enforcementMode="strict",
        jurisdiction="EU",
        deniedRegions=["us-west-2"],
    )
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is False
    assert any(v.severity == "error" and "us-west-2" in v.message for v in violations)


def test_databricks_in_an_allowed_region_has_no_violation() -> None:
    doc = placed_contract(
        "databricks",
        region="eu-central-1",
        enforcementMode="strict",
        jurisdiction="EU",
        allowedRegions=["eu-central-1"],
        deniedRegions=["us-west-2"],
    )
    assert SovereigntyValidator().validate(doc) == (True, [])


#: Every region `SHOW REGIONS` listed on a Snowflake account on 2026-12-14: the
#: Snowflake region id, then the cloud's own region code it names. Snowflake shortens
#: Azure's ``switzerlandnorth`` to ``switzerlandn`` in that list.
SNOWFLAKE_REGIONS = [
    ("AWS_US_WEST_2", "us-west-2"),
    ("AWS_US_EAST_1", "us-east-1"),
    ("AWS_AP_SOUTHEAST_2", "ap-southeast-2"),
    ("AWS_EU_WEST_1", "eu-west-1"),
    ("AWS_AP_SOUTHEAST_1", "ap-southeast-1"),
    ("AWS_CA_CENTRAL_1", "ca-central-1"),
    ("AWS_EU_CENTRAL_1", "eu-central-1"),
    ("AWS_US_EAST_2", "us-east-2"),
    ("AWS_AP_NORTHEAST_1", "ap-northeast-1"),
    ("AWS_AP_SOUTH_1", "ap-south-1"),
    ("AWS_EU_WEST_2", "eu-west-2"),
    ("AWS_AP_NORTHEAST_2", "ap-northeast-2"),
    ("AWS_EU_NORTH_1", "eu-north-1"),
    ("AWS_AP_NORTHEAST_3", "ap-northeast-3"),
    ("AWS_SA_EAST_1", "sa-east-1"),
    ("AWS_EU_WEST_3", "eu-west-3"),
    ("AWS_AP_SOUTHEAST_3", "ap-southeast-3"),
    ("AWS_EU_CENTRAL_2", "eu-central-2"),
    ("AWS_AF_SOUTH_1", "af-south-1"),
    ("AWS_ME_CENTRAL_1", "me-central-1"),
    ("AWS_AP_SOUTHEAST_5", "ap-southeast-5"),
    ("AWS_AP_SOUTHEAST_6", "ap-southeast-6"),
    ("AWS_AP_SOUTHEAST_7", "ap-southeast-7"),
    ("AZURE_EASTUS2", "eastus2"),
    ("AZURE_WESTEUROPE", "westeurope"),
    ("AZURE_AUSTRALIAEAST", "australiaeast"),
    ("AZURE_CANADACENTRAL", "canadacentral"),
    ("AZURE_SOUTHEASTASIA", "southeastasia"),
    ("AZURE_WESTUS2", "westus2"),
    ("AZURE_SWITZERLANDN", "switzerlandn"),
    ("AZURE_CENTRALUS", "centralus"),
    ("AZURE_JAPANEAST", "japaneast"),
    ("AZURE_NORTHEUROPE", "northeurope"),
    ("AZURE_SOUTHCENTRALUS", "southcentralus"),
    ("AZURE_UAENORTH", "uaenorth"),
    ("AZURE_CENTRALINDIA", "centralindia"),
    ("AZURE_UKSOUTH", "uksouth"),
    ("AZURE_MEXICOCENTRAL", "mexicocentral"),
    ("AZURE_KOREACENTRAL", "koreacentral"),
    ("AZURE_SWEDENCENTRAL", "swedencentral"),
    ("AZURE_EASTUS", "eastus"),
    ("AZURE_EASTASIA", "eastasia"),
    ("GCP_US_CENTRAL1", "us-central1"),
    ("GCP_EUROPE_WEST2", "europe-west2"),
    ("GCP_EUROPE_WEST4", "europe-west4"),
    ("GCP_US_EAST4", "us-east4"),
    ("GCP_EUROPE_WEST3", "europe-west3"),
    ("GCP_ME_CENTRAL2", "me-central2"),
    ("GCP_AUSTRALIA_SOUTHEAST2", "australia-southeast2"),
]


@pytest.mark.parametrize("snowflake_region, cloud_region", SNOWFLAKE_REGIONS)
def test_every_snowflake_region_id_reads_as_the_cloud_region_it_names(
    snowflake_region: str, cloud_region: str
) -> None:
    expected = {"switzerlandn": "switzerlandnorth"}.get(cloud_region, cloud_region)
    for spelling in (snowflake_region, f"PUBLIC.{snowflake_region}", snowflake_region.lower()):
        assert snowflake_region_code(spelling) == expected
    binding = placed_contract("snowflake", region=snowflake_region)["exposes"][0]["binding"]
    assert binding_region(binding) == expected


@pytest.mark.parametrize("not_an_id", ["eu-central-1", "westeurope", "AWS", "AWS_", "IBM_EU_1", 5])
def test_a_region_that_is_no_snowflake_region_id_is_kept_as_written(not_an_id: Any) -> None:
    assert snowflake_region_code(not_an_id) == not_an_id


@pytest.mark.parametrize(
    "region, sovereignty",
    [
        ("AWS_EU_CENTRAL_1", {"jurisdiction": "EU"}),
        ("PUBLIC.AWS_EU_CENTRAL_1", {"jurisdiction": "EU"}),
        ("eu-central-1", {"jurisdiction": "EU"}),
        ("AZURE_WESTEUROPE", {"jurisdiction": "EU"}),
        ("GCP_EUROPE_WEST2", {"jurisdiction": "UK"}),
        ("AWS_EU_CENTRAL_2", {"jurisdiction": "CH"}),
        ("AZURE_SWITZERLANDN", {"jurisdiction": "CH"}),
        ("AWS_US_GOV_WEST_1", {"jurisdiction": "US-GOV"}),
        # Letters after the region's number qualify a deployment in that region.
        ("AWS_US_GOV_WEST_1_FHPLUS", {"jurisdiction": "US-GOV"}),
        ("AWS_US_EAST_1_GOV", {"jurisdiction": "US"}),
        ("PUBLIC.AWS_EU_CENTRAL_1", {"jurisdiction": "EU", "allowedRegions": ["eu-central-1"]}),
        ("eu-central-1", {"jurisdiction": "EU", "allowedRegions": ["AWS_EU_CENTRAL_1"]}),
    ],
)
def test_a_snowflake_account_where_the_policy_allows_it_passes(
    region: str, sovereignty: Dict[str, Any]
) -> None:
    doc = placed_contract("snowflake", region=region, enforcementMode="strict", **sovereignty)
    assert SovereigntyValidator().validate(doc) == (True, [])


_MISMATCH = "Region '{}' (jurisdiction: {}) does not match required jurisdiction: EU"
# A Snowflake region id is named as written, with the cloud code it is checked as.
_MISMATCH_AS_WRITTEN = "Region '{}' ({}, jurisdiction: {}) does not match required jurisdiction: EU"
_DENIED = "Region {} is explicitly denied by sovereignty policy"
_SHOWN = {"us-west-2": "'us-west-2'", "AWS_US_WEST_2": "'AWS_US_WEST_2' (us-west-2)"}


@pytest.mark.parametrize(
    "platform, region, sovereignty, message",
    [
        # Zurich is not in the EU: AWS_EU_CENTRAL_2 is eu-central-2, jurisdiction CH.
        (
            "snowflake",
            "AWS_EU_CENTRAL_2",
            {},
            _MISMATCH_AS_WRITTEN.format("AWS_EU_CENTRAL_2", "eu-central-2", "CH"),
        ),
        # Snowflake is a cloud now: a jurisdiction the policy cannot show is one it
        # cannot allow under strict.
        (
            "snowflake",
            "AWS_MARS_CENTRAL_1",
            {},
            _MISMATCH_AS_WRITTEN.format("AWS_MARS_CENTRAL_1", "mars-central-1", "Unknown"),
        ),
        # An AWS binding's region is where its emitter deploys, so a Snowflake id there
        # is not read as the AWS region it would name: policy and deployment would part.
        ("aws", "AWS_EU_CENTRAL_1", {}, _MISMATCH.format("AWS_EU_CENTRAL_1", "Unknown")),
    ]
    + [
        # A denied region is refused whichever spelling the entry and the binding use.
        (
            "snowflake",
            region,
            {"jurisdiction": "US", "enforcementMode": "audit", "deniedRegions": [denied]},
            _DENIED.format(_SHOWN[region]),
        )
        for region in ("us-west-2", "AWS_US_WEST_2")
        for denied in ("us-west-2", "AWS_US_WEST_2", "PUBLIC.AWS_US_WEST_2")
    ]
    + [
        # A qualified deployment is denied by its cloud region's code.
        (
            "snowflake",
            "AWS_US_GOV_WEST_1_DOD",
            {
                "jurisdiction": "US-GOV",
                "enforcementMode": "audit",
                "deniedRegions": ["us-gov-west-1"],
            },
            "Region 'AWS_US_GOV_WEST_1_DOD' (us-gov-west-1) is explicitly denied by sovereignty "
            "policy",
        ),
        # Off Snowflake, region list entries compare as written, as the plan gates do.
        (
            "aws",
            "eu-west-1",
            {"jurisdiction": "Global", "allowedRegions": ["AWS_EU_WEST_1"]},
            "Region 'eu-west-1' not in allowed regions list",
        ),
        # An AWS binding keeps its region as written, so a deny written the same way holds.
        (
            "aws",
            "AWS_US_WEST_2",
            {
                "jurisdiction": "Global",
                "enforcementMode": "audit",
                "deniedRegions": ["AWS_US_WEST_2"],
            },
            "Region 'AWS_US_WEST_2' is explicitly denied by sovereignty policy",
        ),
    ],
)
def test_a_region_the_policy_refuses_is_an_error(
    platform: str, region: str, sovereignty: Dict[str, Any], message: str
) -> None:
    settings = {"enforcementMode": "strict", "jurisdiction": "EU", **sovereignty}
    doc = placed_contract(platform, region=region, **settings)
    is_valid, violations = SovereigntyValidator().validate(doc)
    assert is_valid is False
    assert [v.message for v in violations if v.severity == "error"] == [message]
