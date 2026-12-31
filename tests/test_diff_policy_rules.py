# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff --baseline``: who may use the data with AI, and where it may lie.

Both blocks were read where no contract has them (a root ``agentPolicy``,
``sovereignty.prohibitTransferTo``), so taking AI access away or limiting the regions passed
``--fail-on-breaking``. The gateway decides who gets in; a test here holds the diff to its
decision, policy by policy.
"""

from __future__ import annotations

import copy
import itertools
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fluid_build.api.changelog import compare_contracts
from fluid_build.api.changelog_policy_rules import MODELS, USE_CASES
from fluid_build.output_ports.mcp.policy import OutputPortPolicy
from fluid_build.policy.sovereignty import SovereigntyValidator
from tests.test_diff_changelog import _cli_diff_baseline
from tests.test_diff_expose_fields import _changes, _loans

pytestmark = pytest.mark.unit

Found = List[Tuple[str, str, str]]


def _binding(platform: str, region: Optional[str], table: str = "loans") -> Dict[str, Any]:
    if platform == "local":
        return _loans()["exposes"][0]["binding"]
    location: Dict[str, Any] = {"database": "library", "table": table}
    if platform == "snowflake":
        location["schema"] = "public"
    else:
        location.update(bucket="library-lake", path=f"{table}/")
    if region is not None:
        location["region"] = region
    form = "snowflake_table" if platform == "snowflake" else "parquet"
    return {"platform": platform, "format": form, "location": location}


def _with(policy: Optional[Dict[str, Any]], sovereignty: Optional[Dict[str, Any]] = None):
    """The library's loans, on AWS: a region rule has nothing to refuse of a local file."""
    contract = _loans()
    contract["exposes"][0]["binding"] = _binding("aws", "eu-west-1")
    if policy is not None:
        contract["exposes"][0]["policy"] = {"agentPolicy": policy}
    if sovereignty is not None:
        contract["sovereignty"] = sovereignty
    return contract


def _found(old: Dict[str, Any], new: Dict[str, Any]) -> Found:
    return sorted((c.severity, c.kind, c.path) for c in _changes(compare_contracts(old, new)))


AGENTS = "exposes[0].policy.agentPolicy"


@pytest.mark.parametrize(
    "old, new, expected",
    [
        # A first allow list shuts out everybody it does not name; an empty one, everybody.
        (None, {"allowedModels": ["m-1"]}, ("breaking", "agent_policy_narrowed", "allowedModels")),
        ({}, {"allowedModels": []}, ("breaking", "agent_policy_narrowed", "allowedModels")),
        (
            {"allowedModels": ["m-1", "m-2"]},
            {"allowedModels": ["m-1"]},
            ("breaking", "agent_policy_narrowed", "allowedModels"),
        ),
        ({}, {"deniedModels": ["m-1"]}, ("breaking", "agent_policy_narrowed", "deniedModels")),
        (
            {"allowedUseCases": ["search", "rag"]},
            {"allowedUseCases": ["search"]},
            ("breaking", "agent_policy_narrowed", "allowedUseCases"),
        ),
        ({}, {"deniedUseCases": ["rag"]}, ("breaking", "agent_policy_narrowed", "deniedUseCases")),
        # Access given is named, and is not breaking.
        ({"allowedModels": []}, None, ("non_breaking", "agent_policy_widened", "allowedModels")),
        (
            {"allowedModels": ["m-1"]},
            {"allowedModels": ["m-1", "m-2"]},
            ("non_breaking", "agent_policy_widened", "allowedModels"),
        ),
        ({"deniedModels": ["m-1"]}, {}, ("non_breaking", "agent_policy_widened", "deniedModels")),
        # A list that changes nobody's access.
        (
            {"allowedModels": ["m-1"]},
            {"allowedModels": ["m-1"], "deniedModels": ["m-2"]},
            ("info", "agent_policy_changed", "deniedModels"),
        ),
        # Permissions: a block gives one only by saying ``true``.
        ({}, {"canStore": True}, ("non_breaking", "agent_policy_widened", "canStore")),
        (
            {"canReason": True},
            {"canReason": False},
            ("breaking", "agent_policy_narrowed", "canReason"),
        ),
        ({"canStore": True}, {}, ("breaking", "agent_policy_narrowed", "canStore")),
        # The rest is said, not graded.
        ({}, {"auditRequired": False}, ("info", "agent_policy_changed", "auditRequired")),
        (
            {"retentionPolicy": {"maxRetentionDays": 30}},
            {"retentionPolicy": {"maxRetentionDays": 7}},
            ("info", "agent_policy_changed", "retentionPolicy"),
        ),
        # A permission written out, or left out again, with the same effect.
        ({"canStore": False}, {}, ("info", "agent_policy_changed", "canStore")),
        ({}, {"canReason": False}, ("info", "agent_policy_changed", "canReason")),
        # The gateway refuses calls by the token limits.
        (
            {"maxTokensPerRequest": 8192},
            {"maxTokensPerRequest": 4096},
            ("breaking", "agent_policy_narrowed", "maxTokensPerRequest"),
        ),
        ({}, {"maxTokensPerDay": 1}, ("breaking", "agent_policy_narrowed", "maxTokensPerDay")),
        ({"maxTokensPerDay": 1}, {}, ("non_breaking", "agent_policy_widened", "maxTokensPerDay")),
        # Nothing the gateway counts by, and still a change.
        (
            {"maxTokensPerDay": 64.0},
            {"maxTokensPerDay": 32.0},
            ("info", "agent_policy_changed", "maxTokensPerDay"),
        ),
    ],
)
def test_ai_access(old, new, expected) -> None:
    severity, kind, key = expected
    found = _found(_with(old), _with(new))
    if None in (old, new):
        # A policy that comes or goes whole turns the audit on or off with it, and takes or
        # gives back the two permissions it does not say.
        found.remove(("info", "agent_policy_changed", f"{AGENTS}.auditRequired"))
        for permission in ("canReason", "canStore"):
            found.remove((severity, kind, f"{AGENTS}.{permission}"))
    assert found == [(severity, kind, f"{AGENTS}.{key}")]


@pytest.mark.parametrize(
    "old, new, severity, kind",
    [
        # A block that says nothing gives neither permission.
        (None, {}, "breaking", "agent_policy_narrowed"),
        ({}, None, "non_breaking", "agent_policy_widened"),
    ],
)
def test_a_block_that_says_nothing_comes_or_goes(old, new, severity, kind) -> None:
    assert _found(_with(old), _with(new)) == sorted(
        [
            ("info", "agent_policy_changed", f"{AGENTS}.auditRequired"),
            (severity, kind, f"{AGENTS}.canReason"),
            (severity, kind, f"{AGENTS}.canStore"),
        ]
    )


def test_a_permission_nobody_wrote_is_named_as_the_default() -> None:
    report = compare_contracts(_with(None), _with({"canReason": True}))

    (change,) = [c for c in report.breaking if c.kind == "agent_policy_narrowed"]
    assert change.path == f"{AGENTS}.canStore"
    assert change.description == (
        "AI systems may no longer store the data of expose 'loans' (agentPolicy does not say "
        "canStore, so FLUID's default counts: no)"
    )
    assert (change.before, change.after) == (None, None)


def test_a_list_in_another_order_is_no_change() -> None:
    old, new = {"allowedModels": ["m-1", "m-2"]}, {"allowedModels": ["m-2", "m-1"]}
    assert _found(_with(old), _with(new)) == []


def test_one_model_swapped_for_another_is_lost_and_gained() -> None:
    report = compare_contracts(_with({"allowedModels": ["m-1"]}), _with({"allowedModels": ["m-2"]}))

    lost, _version = report.breaking
    (gained,) = report.non_breaking
    assert (lost.kind, lost.description.rsplit(": ", 1)[1]) == ("agent_policy_narrowed", "m-1")
    assert (gained.kind, gained.description.rsplit(": ", 1)[1]) == ("agent_policy_widened", "m-2")


# ── the gateway decides ──────────────────────────────────────────────────────

_LISTS = (None, (), ("rag",), ("rag", "search"))
_POLICIES = [
    {
        key: list(names)
        for key, names in (("allowed", allowed), ("denied", denied))
        if names is not None
    }
    for allowed, denied in itertools.product(_LISTS, _LISTS)
]


def _gateway(policy: Dict[str, Any]) -> OutputPortPolicy:
    return OutputPortPolicy.from_contract_and_flags(expose={"policy": {"agentPolicy": policy}})


@pytest.mark.parametrize("lists", _POLICIES, ids=str)
@pytest.mark.parametrize("caller", ["rag", "search", "a-name-no-list-holds", None])
@pytest.mark.parametrize("agents", [MODELS, USE_CASES], ids=["model", "use case"])
def test_the_diff_lets_in_whom_the_gateway_lets_in(agents, caller, lists) -> None:
    keys = {"allowed": agents.allow, "denied": agents.deny}
    policy = {keys[key]: names for key, names in lists.items()}
    gateway = _gateway(policy)
    asked = gateway.is_model_allowed if agents is MODELS else gateway.is_use_case_allowed
    gate = agents.gate(policy)
    mine = agents.lets_in_unnamed(policy) if caller is None else gate.lets_in(caller)

    assert mine is asked(caller)[0]
    if caller == "a-name-no-list-holds":
        assert gate.lets_in_others is mine


# ── where the data may lie ───────────────────────────────────────────────────

EU = {"jurisdiction": "EU"}
AUDIT = {"enforcementMode": "audit"}
TIGHT, LOOSE = "sovereignty_regions_narrowed", "sovereignty_residency_loosened"
SHUT_OUT, SAID = "sovereignty_callers_narrowed", "sovereignty_changed"


@pytest.mark.parametrize(
    "old, new, expected",
    [
        # Beside a rule that stands (dataResidency), so that only the named one moves.
        ({**EU}, {**EU, "allowedRegions": ["eu-west-1"]}, {(TIGHT, "allowedRegions")}),
        (
            {"allowedRegions": ["eu-west-1", "eu-north-1"]},
            {"allowedRegions": ["eu-west-1"]},
            {(TIGHT, "allowedRegions")},
        ),
        ({**EU}, {**EU, "deniedRegions": ["eu-west-1"]}, {(TIGHT, "deniedRegions")}),
        (
            {"jurisdiction": "Global"},
            EU,
            {(TIGHT, "jurisdiction"), (SHUT_OUT, "jurisdiction")},
        ),
        # A promise taken back.
        (
            {"allowedRegions": ["eu-west-1"]},
            {"allowedRegions": ["eu-west-1", "us-east-1"]},
            {(LOOSE, "allowedRegions")},
        ),
        (
            {"allowedRegions": ["eu-west-1"]},
            {"allowedRegions": []},
            {(LOOSE, "allowedRegions")},
        ),
        ({**EU, "deniedRegions": ["eu-west-1"]}, EU, {(LOOSE, "deniedRegions")}),
        (EU, {"jurisdiction": "Global"}, {(LOOSE, "jurisdiction")}),
        (EU, {"jurisdiction": "Multi-Region"}, {(LOOSE, "jurisdiction")}),
        (
            EU,
            {"jurisdiction": "US"},
            {(TIGHT, "jurisdiction"), (LOOSE, "jurisdiction"), (SHUT_OUT, "jurisdiction")},
        ),
        (EU, {**EU, "crossBorderTransfer": True}, {(LOOSE, "crossBorderTransfer")}),
        (
            {**EU, "crossBorderTransfer": True},
            EU,
            {(TIGHT, "crossBorderTransfer"), (SHUT_OUT, "crossBorderTransfer")},
        ),
        (EU, {**EU, "dataResidency": False}, {(LOOSE, "dataResidency")}),
        ({**EU, "dataResidency": False}, EU, {(TIGHT, "dataResidency")}),
        # The mode decides what refuses.
        (EU, {**EU, **AUDIT}, {(LOOSE, "enforcementMode")}),
        ({**EU, "enforcementMode": "advisory"}, EU, {(TIGHT, "enforcementMode")}),
        # A block that comes or goes whole: strict, and in one jurisdiction, by default.
        (None, EU, {(TIGHT, "jurisdiction"), (SHUT_OUT, "jurisdiction"), (TIGHT, "")}),
        (EU, None, {(LOOSE, "jurisdiction"), (LOOSE, "")}),
        (None, {"regulatoryFramework": ["GDPR"]}, {(TIGHT, "")}),
        ({"regulatoryFramework": ["GDPR"]}, None, {(LOOSE, "")}),
        (None, {"enforcementMode": "strict"}, {(TIGHT, "enforcementMode")}),
        # Only logged: named, not breaking. A denied region is refused in every mode, and the
        # gateway asks callers where they are in every mode.
        (AUDIT, {**AUDIT, "allowedRegions": ["eu-west-1"]}, set()),
        ({**AUDIT, "allowedRegions": ["eu-west-1"]}, AUDIT, set()),
        (
            {**AUDIT, **EU, "crossBorderTransfer": True},
            {**AUDIT, "crossBorderTransfer": True},
            set(),
        ),
        (None, AUDIT, set()),
        (AUDIT, {**AUDIT, "enforcementMode": "advisory"}, set()),
        (AUDIT, {**AUDIT, "deniedRegions": ["us-east-1"]}, {(TIGHT, "deniedRegions")}),
        ({**AUDIT, "deniedRegions": ["us-east-1"]}, AUDIT, {(LOOSE, "deniedRegions")}),
        (AUDIT, {**AUDIT, **EU}, {(SHUT_OUT, "jurisdiction")}),
        ({**AUDIT, **EU}, AUDIT, {(LOOSE, "jurisdiction")}),
        # The same effect in other words.
        (
            {"allowedRegions": ["eu-west-1"], "deniedRegions": ["us-east-1"]},
            {"allowedRegions": ["eu-west-1"]},
            set(),
        ),
        (EU, {**EU, "crossBorderTransfer": False}, set()),
        ({"jurisdiction": "Global"}, {"jurisdiction": "Multi-Region"}, set()),
        ({**EU, "regulatoryFramework": ["GDPR"]}, EU, set()),
        ({"allowedRegions": ["b", "a"]}, {"allowedRegions": ["a", "b"]}, set()),
    ],
)
def test_residency(old, new, expected) -> None:
    report = compare_contracts(_with(None, old), _with(None, new))

    paths = {(kind, f"sovereignty.{key}" if key else "sovereignty") for kind, key in expected}
    assert {(c.kind, c.path) for c in report.breaking if c.kind != "version_not_bumped"} == paths
    assert {c.kind for c in report.info} <= {SAID}
    assert report.breaking or report.info


def _on(platforms: str, sovereignty: Optional[Dict[str, Any]], *regions: Optional[str]):
    """The library's product with one expose on each of ``platforms``."""
    contract = _with(None, sovereignty)
    first = contract["exposes"][0]
    contract["exposes"] = [
        {**first, "exposeId": f"loans_{i}", "binding": _binding(platform, region, f"loans_{i}")}
        for i, (platform, region) in enumerate(zip(platforms.split("+"), regions, strict=True))
    ]
    return contract


def _on_snowflake(sovereignty: Dict[str, Any]) -> Dict[str, Any]:
    return _on("snowflake", sovereignty, "AWS_EU_CENTRAL_1")


def test_a_snowflake_region_is_one_region_in_both_spellings() -> None:
    named = {"allowedRegions": ["AWS_EU_CENTRAL_1"]}
    same = _found(_on_snowflake(named), _on_snowflake({"allowedRegions": ["eu-central-1"]}))
    denied = _found(
        _on_snowflake(named), _on_snowflake({**named, "deniedRegions": ["eu-central-1"]})
    )

    assert same == [("info", SAID, "sovereignty.allowedRegions")]
    assert denied == [("breaking", TIGHT, "sovereignty.deniedRegions")]


@pytest.mark.parametrize("mode", [{}, AUDIT])
@pytest.mark.parametrize("back", [False, True])
def test_beside_snowflake_another_cloud_still_reads_what_is_written(mode, back) -> None:
    """The AWS expose was denied its region, and with Snowflake's spelling no longer is."""
    old, new = (
        _on("aws+snowflake", {**mode, "deniedRegions": [name]}, "eu-central-1", "AWS_EU_CENTRAL_1")
        for name in ("eu-central-1", "AWS_EU_CENTRAL_1")
    )
    report = compare_contracts(new, old) if back else compare_contracts(old, new)

    kinds = {c.kind for c in report.breaking if c.path == "sovereignty.deniedRegions"}
    assert kinds == {TIGHT, LOOSE}


_LOCAL_AT_ITS_BASE = {
    "jurisdiction": "EU",
    "allowedRegions": ["eu-north-1", "eu-west-1"],
    "deniedRegions": ["us-east-1"],
    "dataResidency": True,
    "enforcementMode": "strict",
}


@pytest.mark.parametrize(
    "key, value, kind",
    [
        ("allowedRegions", ["eu-west-1"], TIGHT),
        ("enforcementMode", "audit", LOOSE),
        ("dataResidency", False, LOOSE),
    ],
)
def test_a_contract_that_an_overlay_puts_on_a_cloud_is_held_to_its_rules(key, value, kind) -> None:
    """Local at its base, as the documentation has it; the overlay is not seen here."""
    changed = {**_LOCAL_AT_ITS_BASE, key: value}
    old, new = (_on("local", block, None) for block in (_LOCAL_AT_ITS_BASE, changed))

    assert (kind, f"sovereignty.{key}") in {
        (c.kind, c.path) for c in compare_contracts(old, new).breaking
    }


@pytest.mark.parametrize("mode", [{}, AUDIT])
def test_a_local_contract_that_lifts_a_deny_is_breaking(mode) -> None:
    """Without an allow list, which would keep the region out all the same."""
    old, new = (
        _on("local", {**mode, **EU, **deny}, None)
        for deny in ({"deniedRegions": ["us-east-1"]}, {})
    )

    assert (LOOSE, "sovereignty.deniedRegions") in {
        (c.kind, c.path) for c in compare_contracts(old, new).breaking
    }


def test_beside_snowflake_a_local_expose_may_be_on_another_cloud_by_its_overlay() -> None:
    old, new = (
        _on("local+snowflake", {"deniedRegions": [name]}, None, "AWS_EU_CENTRAL_1")
        for name in ("eu-central-1", "AWS_EU_CENTRAL_1")
    )

    assert "sovereignty.deniedRegions" in {c.path for c in compare_contracts(old, new).breaking}


def test_the_line_says_whom_the_gateway_serves_now() -> None:
    report = compare_contracts(_with(None, {**EU, "crossBorderTransfer": True}), _with(None, EU))

    (line,) = [c for c in report.breaking if c.kind == SHUT_OUT]
    assert (
        "serves only callers proven to be in EU now, not callers from anywhere" in line.description
    )


def test_two_keys_that_did_it_together_are_not_said_to_do_nothing() -> None:
    new = {"allowedRegions": ["eu-west-1"], "deniedRegions": ["eu-north-1"]}
    report = compare_contracts(
        _with(None, {"allowedRegions": ["eu-west-1", "eu-north-1"]}), _with(None, new)
    )

    assert [c.path for c in report.breaking][:1] == ["sovereignty.allowedRegions"]
    assert report.info == []


@pytest.mark.parametrize(
    "old, new",
    [
        ({**AUDIT, **EU}, {**AUDIT, **EU, "allowedRegions": ["x"]}),
        # These two refuse in every mode, so no line may say that they do not.
        ({**AUDIT, "deniedRegions": ["a", "b"]}, {**AUDIT, "deniedRegions": ["b", "a"]}),
        ({**AUDIT, **EU}, {**AUDIT, **EU, "crossBorderTransfer": False}),
        ({**AUDIT, **EU}, {**EU, "enforcementMode": "advisory"}),
        (EU, {**EU, "crossBorderTransfer": False}),
    ],
)
def test_a_change_that_enforces_nothing_says_that_and_no_more(old, new) -> None:
    (line,) = compare_contracts(_with(None, old), _with(None, new)).info

    assert line.kind == SAID
    assert line.description.endswith(
        "nothing that the policy check or the MCP gateway enforces changes with it"
    )


# ── no placement is refused or let through unseen ────────────────────────────

_PLACES = (
    "eu-west-1",
    "eu-north-1",
    "us-east-1",
    "AWS_EU_WEST_1",
    "AWS_EU_NORTH_1",
    "a-region-no-table-holds",
    None,
)
_BLOCKS: List[Optional[Dict[str, Any]]] = [
    {**rules, **mode}
    for mode in ({}, {"enforcementMode": "advisory"}, AUDIT)
    for rules in (
        {"regulatoryFramework": ["GDPR"]},
        EU,
        {"jurisdiction": "US"},
        {"jurisdiction": "Global", "crossBorderTransfer": True},
        {**EU, "crossBorderTransfer": True},
        {**EU, "dataResidency": False},
        {"allowedRegions": ["eu-west-1"]},
        {"allowedRegions": ["eu-west-1", "us-east-1"], "deniedRegions": ["us-east-1"]},
        {"deniedRegions": ["eu-north-1"], "dataResidency": False},
    )
]


#: The keys that hold more than the places of this test: the inputs of a build, the callers.
_BESIDE = ("dataResidency", "crossBorderTransfer", "jurisdiction")


@pytest.mark.parametrize("platforms", ["aws+aws", "aws+snowflake", "snowflake+gcp"])
def test_what_the_policy_check_refuses_or_lets_through_anew_shows_as_breaking(platforms) -> None:
    named = [
        {**rules, **mode}
        for mode in ({}, AUDIT)
        for rules in ({"allowedRegions": ["AWS_EU_WEST_1"]}, {"deniedRegions": ["AWS_EU_NORTH_1"]})
    ]
    blocks = [None, *_BLOCKS, *named]
    places = list(itertools.product(_PLACES, repeat=2))
    check = SovereigntyValidator()
    verdicts = [
        [check.validate(_on(platforms, block, *pair))[0] for pair in places] for block in blocks
    ]
    assert len({tuple(verdict) for verdict in verdicts}) > 5

    contracts = [_on(platforms, block, None, None) for block in blocks]
    for (i, old), (j, new) in itertools.permutations(enumerate(blocks), 2):
        report = compare_contracts(contracts[i], contracts[j], validate=False)
        beside = [[(block or {}).get(key) for key in _BESIDE] for block in (old, new)]
        assert report.total, (old, new)
        if verdicts[i] != verdicts[j]:
            assert report.has_breaking, (old, new)
        elif beside[0] == beside[1]:
            assert not report.has_breaking, (old, new)


# ── nobody is shut out unseen ────────────────────────────────────────────────

_AGENT_POLICIES: List[Optional[Dict[str, Any]]] = [
    None,
    {"allowedModels": []},
    {"allowedModels": ["m-1"], "deniedUseCases": ["rag"]},
    {"deniedModels": ["m-1"]},
    {"allowedModels": ["m-1", "m-2"], "deniedModels": ["m-2"], "allowedUseCases": ["rag"]},
]
_SOVEREIGNTIES: List[Optional[Dict[str, Any]]] = [
    None,
    EU,
    {"jurisdiction": "US"},
    {**EU, "crossBorderTransfer": True},
    {**EU, "dataResidency": False},
    {**EU, "dataResidency": False, "crossBorderTransfer": True},
    {"jurisdiction": "Global"},
    {**EU, **AUDIT},
    {**AUDIT, "jurisdiction": "US"},
]
_STATES = list(itertools.product(_AGENT_POLICIES, _SOVEREIGNTIES))
_CALLERS = list(
    itertools.product(["m-1", "m-2", "m-3", None], ["rag", "search", None], ["EU", "US", None])
)


def _served(contract: Dict[str, Any]) -> List[bool]:
    gateway = OutputPortPolicy.from_contract_and_flags(
        expose=contract["exposes"][0], contract=contract
    )
    return [
        gateway.check_tool_call(
            tool="describe",
            model_id=model,
            use_case=use_case,
            caller_jurisdiction=jurisdiction,
            caller_jurisdiction_verified=jurisdiction is not None,
        )[0]
        for model, use_case, jurisdiction in _CALLERS
    ]


def test_whom_the_gateway_shuts_out_shows_as_breaking_and_whom_it_lets_in_shows() -> None:
    contracts = [_with(policy, sovereignty) for policy, sovereignty in _STATES]
    served = [_served(contract) for contract in contracts]
    assert any(map(any, served)) and not all(map(all, served))

    for (i, old), (j, new) in itertools.permutations(enumerate(contracts), 2):
        report = compare_contracts(old, new, validate=False)
        pairs = list(zip(served[i], served[j], strict=True))
        if (True, False) in pairs:
            assert report.has_breaking, (_STATES[i], _STATES[j])
        if (False, True) in pairs:
            assert report.total, (_STATES[i], _STATES[j])


@pytest.mark.parametrize(
    "policy, sovereignty",
    [
        ({"allowedModels": "m-1", "maxTokensPerDay": "many"}, {"jurisdiction": ["EU", "UK"]}),
        ({True: 1, "maxTokensPerDay": 5}, {"allowedRegions": "eu-west-1", 3: 4}),
        (["m-1"], "EU"),
        (7, {"enforcementMode": ["strict"], "crossBorderTransfer": "yes"}),
    ],
)
def test_a_contract_still_being_repaired_is_compared_and_said(policy, sovereignty) -> None:
    """``fluid forge`` shows this diff before it writes, for contracts no schema accepts yet."""
    old, broken = _with({"canStore": True}, {"jurisdiction": "EU"}), _with(policy, sovereignty)
    for before, after in ((old, broken), (broken, old), (broken, broken)):
        report = compare_contracts(before, after, validate=False)
        paths = {c.path.split(".")[0] for c in _changes(report)}
        assert paths == (set() if before is after else {"exposes[0]", "sovereignty"})


def test_each_kind_says_what_a_reader_must_know() -> None:
    report = compare_contracts(_with(None, EU), _with(None, {"jurisdiction": "US"}))

    said = {c.kind: c.description for c in report.breaking}
    assert "may have to move" in said[TIGHT] and "EU, now US" in said[TIGHT]
    assert "promised to stay in" in said[LOOSE] and "EU, now US" in said[LOOSE]
    assert "shut out" in said[SHUT_OUT] and "proven to be in US" in said[SHUT_OUT]


@pytest.mark.parametrize(
    "old, new, rc",
    [
        (_with(None), _with({"allowedModels": []}), 1),
        (_with({"allowedModels": []}), _with(None), 0),
        (_with({"maxTokensPerDay": 9000}), _with({"maxTokensPerDay": 90}), 1),
        (_with(None, EU), _with(None, {**EU, "crossBorderTransfer": True}), 1),
        (_with(None), _with(None, EU), 1),
        (_with(None, EU), _with(None), 1),
        (_with(None, EU), _with(None, {**EU, "regulatoryFramework": ["GDPR"]}), 0),
        (_with(None), _with(None, {**AUDIT, "allowedRegions": ["eu-west-1"]}), 0),
    ],
)
def test_the_gate_fails_where_access_or_residency_breaks(tmp_path, old, new, rc) -> None:
    assert _cli_diff_baseline(tmp_path, old, new, fail_on_breaking=True)[0] == rc


def test_the_impact_report_files_both_under_governance() -> None:
    from fluid_build.api.impact import build_impact

    old, new = _with({}), _with({"allowedModels": ["m-1"]}, EU)
    impact = build_impact(old, new, compare_contracts(old, new), consumers={"items": []})

    assert {c["path"] for c in impact["governance_and_target"]["policy"]} == {
        f"{AGENTS}.allowedModels",
        "sovereignty.jurisdiction",
        "sovereignty",
        "exposes[0].version",
    }
    assert impact["consumer_interface"]["status"] == "unchanged"


def test_an_access_rule_beside_the_policy_is_said_too() -> None:
    old = _with(None)
    new = copy.deepcopy(old)
    new["exposes"][0]["policy"] = {"classification": "Confidential"}

    ((severity, kind, path),) = _found(old, new)
    assert (severity, kind, path) == (
        "info",
        "expose_field_not_compared",
        "exposes[0].policy.classification",
    )
