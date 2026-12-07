# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract's ``privacy`` block, enforced on an output-checked profile.

The records are a library's branches and member cards. The block may only tighten what a
profile does without it, except ``formalDpRequired: false``, the owner's opt-in to an
output-checked profile; a block that cannot be read as written refuses the profile.
"""

from __future__ import annotations

import json
import math
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.forge_datamodel.privacy_policy import PolicyBroken, read_policy
from fluid_build.profiler import disclosure, history, policy, runner
from tests.profiler import _library as library
from tests.profiler._audits import needs_audits

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _history_withheld_without_its_audits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tracked column here fails the rule, and its audits read their whole budget before
    withholding it whole. These tests read something else, so the column is withheld whole
    without the audits, as it is after them. One test below runs the release in full."""
    monkeypatch.setattr(history, "_released_entries", lambda *args, **kwargs: None)


#: The release, as the test that runs it in full puts it back.
_RELEASE = history._released_entries


BRANCHES = library.keys(12)
MEMBERS = library.spread(BRANCHES, [20] * 12)


def _with_block(block: Any, built: Any = None) -> Dict[str, Any]:
    built = library.contract() if built is None else built
    built["privacy"] = block
    return built


# -- reading the block -----------------------------------------------------------------------------


def test_a_contract_without_the_block_has_no_policy():
    assert read_policy(library.contract()) is None


def test_every_member_left_out_takes_forge_s_own_default():
    read = read_policy(_with_block({"maxRho": 0.5}))
    assert read is not None
    assert read.formal_dp_required is True
    assert read.minimum_cell == 10
    assert read.sensitive == ()
    assert (read.unit_expose, read.unit_key) == (None, None)


def test_max_rho_is_the_decimal_the_owner_wrote_not_the_float_beside_it():
    read = read_policy(_with_block({"maxRho": 0.1}))
    assert read is not None and read.max_rho == Fraction(1, 10)
    assert read.max_rho_text == "0.1"
    whole = read_policy(_with_block({"maxRho": 1}))
    assert whole is not None and whole.max_rho == 1 and whole.max_rho_text == "1"


@pytest.mark.parametrize(
    "block",
    [
        None,
        {},
        [],
        {"maxRho": math.nan},
        {"maxRho": math.inf},
        {"maxRho": 0},
        {"maxRho": 1.5},
        {"maxRho": "0.5"},
        {"maxRho": True},
        {"formalDpRequired": "false"},
        {"formalDpRequired": 0},
        {"minimumCell": 5},
        {"minimumCell": 12.5},
        {"minimumCell": True},
        {"minimumCell": 2**53},
        {"sensitiveColumns": []},
        {"sensitiveColumns": [{"expose": "branch"}]},
        {"sensitiveColumns": [{"expose": "branch", "column": "town"}]},
        {"sensitiveColumns": [{"expose": "shelf", "column": "city"}]},
        {"sensitiveColumns": [{"expose": "branch", "column": "city", "why": "x"}]},
        {
            "sensitiveColumns": [
                {"expose": "branch", "column": "city"},
                {"expose": "branch", "column": "city"},
            ]
        },
        {"unit": {"expose": "shelf"}},
        {"unit": {"expose": "branch", "key": "town"}},
        {"unit": {"key": "city"}},
        {"unit": "branch"},
        {"maxRho": 0.5, "budget": 2},
    ],
)
def test_a_block_that_cannot_be_read_as_written_is_refused(block):
    with pytest.raises(PolicyBroken) as refused:
        read_policy(_with_block(block))
    assert "privacy" in str(refused.value)


def test_the_refusal_of_a_block_names_its_member_and_no_count():
    with pytest.raises(PolicyBroken) as refused:
        read_policy(_with_block({"minimumCell": 5}))
    assert "privacy.minimumCell" in str(refused.value) and " 5" not in str(refused.value)


# -- an output-checked profile -----------------------------------------------------------------------


def _profile(tmp_path: Path, built: Dict[str, Any], branch_rows: Any = None) -> Any:
    pytest.importorskip("flux_stats.profile")
    return library.profile(
        tmp_path,
        built,
        library.branches(BRANCHES) if branch_rows is None else branch_rows,
        library.cards(MEMBERS),
    )


@pytest.mark.parametrize("block", [{"maxRho": 0.5}, {"formalDpRequired": True}])
def test_an_output_checked_profile_is_refused_where_the_block_requires_the_formal_guarantee(
    tmp_path, block
):
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, _with_block(block))
    assert refused.value.event == "profile_policy_needs_formal_privacy"
    assert refused.value.context["read"] == "nothing: no record was read"
    assert "formalDpRequired" in str(refused.value)


def test_a_block_that_cannot_be_enforced_refuses_the_profile_before_any_read(tmp_path):
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, _with_block({"formalDpRequired": False, "minimumCell": 5}))
    assert refused.value.event == "profile_privacy_policy_invalid"
    assert "privacy.minimumCell" in str(refused.value)


def test_the_owner_s_opt_in_writes_the_output_checked_profile_as_before(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = _profile(tmp_path / "a", library.contract())
    opted = _profile(tmp_path / "b", _with_block({"formalDpRequired": False}))
    assert opted.canonical == plain.canonical


def test_a_minimum_cell_raises_the_output_check_and_names_the_raised_rule(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    default = _profile(tmp_path / "a", _with_block({"formalDpRequired": False, "minimumCell": 10}))
    assert set(default.document["disclosureRules"]) >= {disclosure.ACRO_DEFAULT.name}
    raised = _profile(tmp_path / "b", _with_block({"formalDpRequired": False, "minimumCell": 21}))
    rules = raised.document["disclosureRules"]
    assert policy.RAISED_RULE_NAME in rules
    assert disclosure.ACRO_DEFAULT.name not in rules
    assert rules[policy.RAISED_RULE_NAME]["minimumCell"] == 21
    # 20 member cards a branch: a cell of one branch's cards is published at 10, withheld at 21.
    assert raised.canonical != default.canonical
    text = raised.canonical.decode("utf-8")
    assert f'"disclosure":"{disclosure.ACRO_DEFAULT.name}"' not in text


def test_a_sensitive_column_is_named_as_not_profiled_and_nothing_about_it_is_published(tmp_path):
    rows = [{**row, "city": f"town-{n}"} for n, row in enumerate(library.branches(BRANCHES))]
    found = _profile(
        tmp_path,
        _with_block(
            {
                "formalDpRequired": False,
                "sensitiveColumns": [{"expose": "branch", "column": "city"}],
            }
        ),
        rows,
    )
    assert "city" not in found.canonical.decode("utf-8")
    assert "town-" not in found.canonical.decode("utf-8")
    assert "branch" not in found.document.get("references", {})
    branch = next(table for table in found.tables if table.plan.expose_id == "branch")
    assert ("city", policy.SENSITIVE_REASON) in branch.plan.skipped


@needs_audits
def test_a_raised_minimum_cell_holds_through_the_full_release_of_a_tracked_history(
    tmp_path, monkeypatch
):
    released: List[str] = []

    def counted(context: Any, column: Any, *args: Any, **kwargs: Any) -> Any:
        released.append(column.name)
        return _RELEASE(context, column, *args, **kwargs)

    monkeypatch.setattr(history, "_released_entries", counted)
    found = _profile(tmp_path, _with_block({"formalDpRequired": False, "minimumCell": 21}))
    assert released  # the followed key's history went through the release and its audits
    rules = found.document["disclosureRules"]
    assert policy.RAISED_RULE_NAME in rules and disclosure.ACRO_DEFAULT.name not in rules


def test_a_public_table_that_holds_a_sensitive_column_is_never_copied_whole(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    published = _profile(tmp_path / "a", _with_block({"formalDpRequired": False}))
    assert "branch" in published.document["references"]
    held = _profile(
        tmp_path / "b",
        _with_block(
            {
                "formalDpRequired": False,
                "sensitiveColumns": [{"expose": "branch", "column": "city"}],
            }
        ),
    )
    assert "branch" not in held.document.get("references", {})
    said = dict(held.not_measured)["reference table branch"]
    assert "'city'" in said and "sensitive" in said


def test_a_relationship_keyed_on_a_sensitive_column_is_left_out(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    counted = _profile(tmp_path / "a", _with_block({"formalDpRequired": False}))
    assert counted.document.get("relationships")
    held = _profile(
        tmp_path / "b",
        _with_block(
            {
                "formalDpRequired": False,
                "sensitiveColumns": [{"expose": "card", "column": "branch_id"}],
            }
        ),
    )
    assert not held.document.get("relationships")
    assert "branch_id" not in json.dumps(held.document["tables"]["card"])


def test_the_contract_the_caller_holds_is_left_as_it_is(tmp_path):
    built = _with_block(
        {"formalDpRequired": False, "sensitiveColumns": [{"expose": "branch", "column": "city"}]}
    )
    before = json.dumps(built, sort_keys=True)
    _profile(tmp_path, built)
    assert json.dumps(built, sort_keys=True) == before


# -- a private release, as the block allows it ---------------------------------------------------------


def _release_policy(**block: Any) -> Any:
    return read_policy(_with_block(block))


def test_a_loss_above_max_rho_is_refused_and_one_at_it_is_taken():
    capped = _release_policy(maxRho=0.25)
    with pytest.raises(policy.PolicyRefused) as refused:
        policy.check_release(
            capped, rho=Fraction(26, 100), unit="branch", unit_key=None,
            release_table=None, follows=False, rederive=False,
        )  # fmt: skip
    assert refused.value.event == "profile_release_rho_above_policy"
    assert "privacy.maxRho 0.25" in str(refused.value)
    assert "--rho 0.25 or less" in refused.value.context["next"]
    policy.check_release(
        capped, rho=Fraction(1, 4), unit="branch", unit_key=None,
        release_table=None, follows=False, rederive=False,
    )  # fmt: skip


def test_a_record_that_states_more_than_max_rho_is_not_drawn_again():
    with pytest.raises(policy.PolicyRefused) as refused:
        policy.check_release(
            _release_policy(maxRho=0.25), rho=Fraction(1, 2), unit="branch", unit_key=None,
            release_table=None, follows=False, rederive=True,
        )  # fmt: skip
    assert "the release record states above" in str(refused.value)
    assert "new release record" in refused.value.context["next"]


@pytest.mark.parametrize(
    "block, stated, taken",
    [
        ({"expose": "branch"}, dict(unit="branch"), True),
        ({"expose": "branch"}, dict(unit="branch", unit_key=("city",)), True),
        ({"expose": "branch"}, dict(unit="branch", follows=True), True),
        ({"expose": "branch"}, dict(unit="branch", release_table="card"), True),
        ({"expose": "branch"}, dict(unit="card"), False),
        ({"expose": "card", "key": "member_id"}, dict(unit="card", unit_key=("member_id",)), True),
        ({"expose": "card", "key": "member_id"}, dict(unit="card"), False),
        ({"expose": "card", "key": "member_id"}, dict(unit="card", unit_key=("branch_id",)), False),
        (
            {"expose": "card", "key": "member_id"},
            dict(unit="card", unit_key=("member_id", "branch_id")),
            False,
        ),
        ({"expose": "card", "key": "member_id"}, dict(unit="card", follows=True), False),
        (
            {"expose": "card", "key": "member_id"},
            dict(unit="card", unit_key=("member_id",), release_table="branch"),
            False,
        ),
    ],
)
def test_a_release_is_made_for_the_block_s_privacy_unit(block, stated, taken):
    arguments = dict(rho=Fraction(1, 4), unit_key=None, release_table=None, follows=False)
    arguments.update(stated)
    unit = arguments.pop("unit")
    check = lambda: policy.check_release(  # noqa: E731
        _release_policy(unit=block), unit=unit, rederive=False, **arguments
    )
    if taken:
        check()
        return
    with pytest.raises(policy.PolicyRefused) as refused:
        check()
    assert refused.value.event == "profile_release_unit_not_policy"
    assert block["expose"] in refused.value.context["next"]


@pytest.mark.parametrize(
    "block, stated",
    [
        ({"expose": "branch"}, dict(unit="card")),
        ({"expose": "card", "key": "member_id"}, dict(unit="card", follows=True)),
        ({"expose": "card", "key": "member_id"}, dict(unit="card", release_table="branch")),
    ],
)
def test_a_re_derived_release_is_pointed_at_a_step_that_works_with_no_flag(block, stated):
    # --privacy-unit, --unit-key, --release-table and --follow are refused with --rederive, which
    # takes them from the record, so the step named is a new record or a change of the contract
    arguments = dict(rho=Fraction(1, 4), unit_key=None, release_table=None, follows=False)
    arguments.update(stated)
    unit = arguments.pop("unit")
    with pytest.raises(policy.PolicyRefused) as refused:
        policy.check_release(_release_policy(unit=block), unit=unit, rederive=True, **arguments)
    assert refused.value.event == "profile_release_unit_not_policy"
    said = refused.value.context["next"]
    assert "new release record" in said or "in the contract" in said
    assert not any(flag in said for flag in ("--privacy-unit", "--unit-key", "--release-table"))
    assert "--follow" not in said


def test_no_block_leaves_a_release_as_it_was():
    policy.check_release(
        None, rho=Fraction(1), unit="card", unit_key=None,
        release_table=None, follows=True, rederive=False,
    )  # fmt: skip


# -- a request that lists a sensitive column ------------------------------------------------------


def _requested(tmp_path: Path, *, strict: bool = False) -> Any:
    pytest.importorskip("flux_stats.profile")
    from fluid_build.profiler._stats import (
        Request,
        RequestColumn,
        RequestTable,
        load_backend,
    )

    asked = Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(
            RequestTable(
                "branch",
                True,
                (
                    RequestColumn("branch_id", "category"),
                    RequestColumn("city", "category", ("count", "distinctCount")),
                ),
            ),
        ),
    )
    rows = [{**row, "city": f"town-{n}"} for n, row in enumerate(library.branches(BRANCHES))]
    return runner.profile_exposes(
        _with_block(
            {
                "formalDpRequired": False,
                "sensitiveColumns": [{"expose": "branch", "column": "city"}],
            }
        ),
        [runner.ExposeSource("branch", library.write(tmp_path / "b.ndjson", rows))],
        backend=load_backend(),
        request=asked,
        strict=strict,
    )


def test_a_request_that_lists_a_sensitive_column_gets_it_named_as_not_profiled(tmp_path):
    found = _requested(tmp_path)
    text = found.canonical.decode("utf-8")
    assert "city" not in text and "town-" not in text
    branch = found.tables[0]
    assert ("city", policy.SENSITIVE_REASON) in branch.plan.skipped


def test_strict_refuses_a_request_that_asks_about_a_sensitive_column_before_any_read(tmp_path):
    with pytest.raises(runner.ProfileError) as refused:
        _requested(tmp_path, strict=True)
    said = str(refused.value) + json.dumps(refused.value.context)
    assert "city" in said and "town-" not in said


def _history_of_a_withheld_column(tmp_path: Path, strict: bool) -> Any:
    from fluid_build.profiler._stats import (
        Request,
        RequestColumn,
        RequestHistory,
        RequestTable,
        load_backend,
    )

    asked = Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(
            RequestTable(
                "card",
                True,
                (RequestColumn("member_id", "number"),),
                history=RequestHistory(("branch_id",)),
            ),
        ),
    )
    return runner.profile_exposes(
        _with_block(_sensitive("card.branch_id")),
        [runner.ExposeSource("card", library.write(tmp_path / "c.ndjson", library.cards(MEMBERS)))],
        backend=load_backend(),
        request=asked,
        strict=strict,
    )


def test_a_history_asked_of_a_withheld_column_is_named_with_the_privacy_reason(tmp_path):
    result = _history_of_a_withheld_column(tmp_path, strict=False)
    reasons = dict(result.not_measured)
    assert reasons["history of card.branch_id"] == policy.SENSITIVE_REASON


def test_strict_refuses_a_history_asked_of_a_withheld_column_before_any_read(tmp_path):
    with pytest.raises(runner.ProfileError) as refused:
        _history_of_a_withheld_column(tmp_path, strict=True)
    said = str(refused.value) + json.dumps(refused.value.context)
    assert "history of card.branch_id" in said
    assert policy.SENSITIVE_REASON in said


def test_a_history_asked_of_a_column_of_an_unread_type_is_as_before_without_a_block(tmp_path):
    """Only the privacy block changes how a history ask over a column left unread is named."""
    from fluid_build.profiler._stats import (
        Request,
        RequestColumn,
        RequestHistory,
        RequestTable,
        load_backend,
    )

    built = library.contract()
    for column in _card(built)["contract"]["schema"]:
        if column["name"] == "branch_id":
            column["type"] = "binary"
    asked = Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(
            RequestTable(
                "card",
                True,
                (RequestColumn("member_id", "number"),),
                history=RequestHistory(("branch_id",)),
            ),
        ),
    )
    for strict in (False, True):
        result = runner.profile_exposes(
            built,
            [runner.ExposeSource("card", library.write(tmp_path / "c.ndjson", library.cards(MEMBERS)))],
            backend=load_backend(),
            request=asked,
            strict=strict,
        )  # fmt: skip
        assert dict(result.not_measured)["history of card.branch_id"] == (
            "it is not a column fluid profile reads"
        )


# -- review round 1 ---------------------------------------------------------------------------------


def test_a_unit_key_written_as_null_is_refused_not_read_as_no_key():
    with pytest.raises(PolicyBroken) as refused:
        read_policy(_with_block({"unit": {"expose": "card", "key": None}}))
    assert "privacy.unit.key" in str(refused.value)


@pytest.mark.parametrize("name", [["x"], {"x": 1}])
def test_an_unhashable_column_name_is_a_named_refusal_not_a_crash(tmp_path, name):
    built = library.contract(branch_columns=[{"name": name, "type": "string"}])
    built = _with_block(
        {"formalDpRequired": False, "sensitiveColumns": [{"expose": "branch", "column": "city"}]},
        built,
    )
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, built)
    assert refused.value.event == "profile_expose_has_no_schema"


def test_a_block_that_withholds_every_column_says_so(tmp_path):
    built = _with_block(
        {
            "formalDpRequired": False,
            "sensitiveColumns": [
                {"expose": "branch", "column": "branch_id"},
                {"expose": "branch", "column": "city"},
            ],
        }
    )
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, built)
    assert refused.value.event == "profile_policy_withholds_every_column"
    assert "exposes[branch]" in str(refused.value)


def _fact_profile(tmp_path: Path, block: Dict[str, Any]) -> Any:
    pytest.importorskip("flux_stats.profile")
    from fluid_build.profiler._stats import (
        Request,
        RequestColumn,
        RequestFact,
        RequestTable,
        load_backend,
    )

    built = library.contract(
        expose={
            "contract": {
                "schema": library.contract()["exposes"][0]["contract"]["schema"],
                "invariants": [{"id": "city_known", "check": "city IS NOT NULL"}],
            }
        }
    )
    asked = Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(RequestTable("branch", True, (RequestColumn("branch_id", "category"),)),),
        facts=(RequestFact("branch.city_known", "branch", "city_known"),),
    )
    return runner.profile_exposes(
        _with_block(block, built),
        [
            runner.ExposeSource(
                "branch", library.write(tmp_path / "b.ndjson", library.branches(BRANCHES))
            )
        ],
        backend=load_backend(),
        request=asked,
    )


def test_a_fact_whose_rule_reads_a_sensitive_column_is_not_measured_and_says_why(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    measured = _fact_profile(tmp_path / "a", {"formalDpRequired": False})
    assert measured.document.get("invariants")
    held = _fact_profile(
        tmp_path / "b",
        {"formalDpRequired": False, "sensitiveColumns": [{"expose": "branch", "column": "city"}]},
    )
    assert not held.document.get("invariants")
    said = dict(held.not_measured)
    reason = next(why for what, why in said.items() if "city_known" in what)
    assert "'city'" in reason and "sensitiveColumns" in reason


def test_a_bundle_block_that_names_a_sensitive_column_is_refused_naming_the_privacy_block(
    tmp_path,
):
    pytest.importorskip("flux_stats.fidelity")
    import copy as copying

    from fluid_build.profiler import _stats, bundle
    from tests.profiler import test_bundle_flux_stats as fidelity

    directory = fidelity._bundle(tmp_path, fidelity.PROPERTIES, None, "fail")
    block = bundle.read_bundle_block(directory, fidelity.EXPOSE, _stats.load_backend())
    built = copying.deepcopy(fidelity.CONTRACT)
    built["fluidVersion"] = "0.7.7"
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [{"expose": fidelity.EXPOSE, "column": "qty"}],
    }
    with pytest.raises(runner.ProfileError) as refused:
        runner.profile_expose(
            built,
            fidelity.EXPOSE,
            source=fidelity._slice(tmp_path, fidelity._rows(40)),
            backend=_stats.load_backend(),
            cwd=tmp_path,
            bundle=block,
        )
    assert refused.value.event == "profile_bundle_block_refused"
    assert "privacy block" in refused.value.context["next"]
    assert "'qty'" in refused.value.context["next"]


# -- a column the contract ties to a sensitive one ---------------------------------------------------


def _sensitive(*columns: str) -> Dict[str, Any]:
    """The block that opts in to an output-checked profile and lists ``expose.column`` names."""
    return {
        "formalDpRequired": False,
        "sensitiveColumns": [
            {"expose": name.split(".")[0], "column": name.split(".")[1]} for name in columns
        ],
    }


def _reasons(built: Dict[str, Any]) -> Dict[Any, str]:
    return policy.withheld_reasons(read_policy(built), built)


def test_a_sensitive_parent_key_withholds_the_child_key_that_holds_its_values(tmp_path):
    found = _profile(tmp_path, _with_block(_sensitive("branch.branch_id")))
    card = next(table for table in found.tables if table.plan.expose_id == "card")
    tied = dict(card.plan.skipped)["branch_id"]
    assert tied.startswith(policy.TIED_REASON_PREFIX)
    assert "branch.branch_id (relationship)" in tied
    assert "lists it in sensitiveColumns" not in tied
    assert "branch_id" not in json.dumps(found.document["tables"]["card"])
    assert not found.document.get("relationships")


def test_a_sensitive_child_key_withholds_the_parent_key_so_the_table_is_not_copied_whole(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert (
        "branch"
        in _profile(tmp_path / "a", _with_block({"formalDpRequired": False})).document["references"]
    )
    found = _profile(tmp_path / "b", _with_block(_sensitive("card.branch_id")))
    branch = next(table for table in found.tables if table.plan.expose_id == "branch")
    assert dict(branch.plan.skipped)["branch_id"].startswith(policy.TIED_REASON_PREFIX)
    assert "branch" not in found.document.get("references", {})


def test_a_sensitive_start_of_a_validity_window_withholds_its_end(tmp_path):
    built = _with_block(_sensitive("card.valid_from"))
    assert "validity chain" in _reasons(built)[("card", "valid_to")]
    found = _profile(tmp_path, built)
    card = next(table for table in found.tables if table.plan.expose_id == "card")
    assert dict(card.plan.skipped)["valid_to"].startswith(policy.TIED_REASON_PREFIX)
    assert "valid_to" not in found.canonical.decode("utf-8")
    assert "valid_from" not in found.canonical.decode("utf-8")


def test_a_sensitive_end_of_a_validity_window_withholds_its_start():
    assert ("card", "valid_from") in _reasons(_with_block(_sensitive("card.valid_to")))


def _priced(rule: Dict[str, Any]) -> Dict[str, Any]:
    schema = [
        {"name": "branch_id", "type": "string"},
        {"name": "city", "type": "string"},
        {"name": "price", "type": "integer"},
        {"name": "qty", "type": "integer"},
        {"name": "total", "type": "integer"},
    ]
    return library.contract(
        related=False,
        expose={"contract": {"schema": schema, "invariants": [rule]}},
    )


def test_the_target_of_a_derive_is_withheld_with_a_column_its_expression_reads(tmp_path):
    rule = {"id": "total_is_price_qty", "derive": "total", "expr": "price * qty"}
    built = _with_block(_sensitive("branch.qty"), _priced(rule))
    reasons = _reasons(built)
    assert "branch.qty (derive)" in reasons[("branch", "total")]
    assert ("branch", "price") not in reasons
    rows = [
        {**row, "price": 3, "qty": n, "total": 3 * n}
        for n, row in enumerate(library.branches(BRANCHES))
    ]
    found = _profile(tmp_path, built, rows)
    text = found.canonical.decode("utf-8")
    assert "total" not in text and "qty" not in text and '"price"' in text


def test_a_derive_that_is_one_column_bare_ties_both_ways():
    rule = {"id": "copy", "derive": "total", "expr": "price"}
    assert ("branch", "price") in _reasons(_with_block(_sensitive("branch.total"), _priced(rule)))
    assert ("branch", "total") in _reasons(_with_block(_sensitive("branch.price"), _priced(rule)))


def test_a_derive_that_is_not_one_column_does_not_tie_its_target_back():
    rule = {"id": "total_is_price_qty", "derive": "total", "expr": "price * qty"}
    reasons = _reasons(_with_block(_sensitive("branch.total"), _priced(rule)))
    assert set(reasons) == {("branch", "total")}


def test_an_aggregate_that_names_its_column_ties_the_parent_to_the_child_column():
    built = library.contract()
    built["exposes"][0]["contract"]["schema"].append({"name": "last_valid", "type": "date"})
    built["exposes"][0]["contract"]["invariants"] = [
        {
            "id": "last_valid",
            "derive": "last_valid",
            "aggregate": {
                "function": "max",
                "column": "valid_to",
                "from": "card",
                "via": "home_branch",
            },
        }
    ]
    reasons = _reasons(_with_block(_sensitive("card.valid_to"), built))
    assert "card.valid_to (derive)" in reasons[("branch", "last_valid")]
    assert ("card", "valid_to") in _reasons(_with_block(_sensitive("branch.last_valid"), built))


def test_a_tie_of_a_tie_is_withheld_and_names_the_listed_column():
    rule = {"id": "code_is_key", "derive": "code", "expr": "branch_id"}
    built = library.contract(
        branch_columns=[{"name": "code", "type": "string"}],
        expose={
            "contract": {
                "schema": [
                    {"name": "branch_id", "type": "string"},
                    {"name": "city", "type": "string"},
                    {"name": "code", "type": "string"},
                ],
                "invariants": [rule],
            }
        },
    )
    reasons = _reasons(_with_block(_sensitive("card.branch_id"), built))
    assert reasons[("card", "branch_id")] == policy.SENSITIVE_REASON
    assert reasons[("branch", "branch_id")].startswith(policy.TIED_REASON_PREFIX)
    assert "card.branch_id" in reasons[("branch", "code")]
    assert "city" not in {column for _, column in reasons}


def test_withheld_columns_holds_the_listed_and_the_tied_ones():
    built = _with_block(_sensitive("branch.branch_id"))
    held = policy.withheld_columns(read_policy(built), built)
    assert held == {"branch": frozenset({"branch_id"}), "card": frozenset({"branch_id"})}


def test_a_tie_the_contract_does_not_declare_is_not_followed():
    built = library.contract(related=False)
    assert set(_reasons(_with_block(_sensitive("branch.branch_id"), built))) == {
        ("branch", "branch_id")
    }


def test_a_table_whose_every_column_is_listed_or_tied_is_refused(tmp_path):
    built = _with_block(_sensitive("branch.city", "card.branch_id"))
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, built)
    assert refused.value.event == "profile_policy_withholds_every_column"
    assert "exposes[branch]" in str(refused.value)


def test_the_contract_the_caller_holds_is_left_as_it_is_when_a_tie_is_followed(tmp_path):
    built = _with_block(_sensitive("branch.branch_id"))
    before = json.dumps(built, sort_keys=True)
    _profile(tmp_path, built)
    assert json.dumps(built, sort_keys=True) == before


@pytest.mark.parametrize("expr", ["price *", "nope + 1", "qty ||| 2"])
def test_a_derive_whose_expression_cannot_be_read_is_withheld_beside_any_withheld_column(expr):
    rule = {"id": "unread", "derive": "total", "expr": expr}
    reasons = _reasons(_with_block(_sensitive("branch.qty"), _priced(rule)))
    assert ("branch", "total") in reasons


def test_a_derive_that_reads_through_a_relationship_is_withheld_with_that_column():
    built = library.contract()
    card = next(each for each in built["exposes"] if each["exposeId"] == "card")
    card["contract"]["schema"].append({"name": "home_city", "type": "string"})
    card["contract"]["invariants"] = [
        {"id": "home_city", "derive": "home_city", "expr": "home_branch.city"}
    ]
    reasons = _reasons(_with_block(_sensitive("branch.city"), built))
    assert ("card", "home_city") in reasons


# -- shared columns, shared attributes, dependencies and a lifecycle ---------------------------------


def _card(built: Dict[str, Any]) -> Dict[str, Any]:
    return next(each for each in built["exposes"] if each["exposeId"] == "card")


def _branch(built: Dict[str, Any]) -> Dict[str, Any]:
    return next(each for each in built["exposes"] if each["exposeId"] == "branch")


def _with_card_city(built: Dict[str, Any], **relationship: Any) -> Dict[str, Any]:
    _card(built)["contract"]["schema"].append({"name": "city", "type": "string"})
    _card(built)["semantics"]["relationships"][0].update(relationship)
    return built


def test_a_shared_column_is_withheld_with_the_target_column_it_copies(tmp_path):
    built = _with_card_city(library.contract(), sharedColumns=["city"])
    reasons = _reasons(_with_block(_sensitive("branch.city"), built))
    assert "branch.city (shared column)" in reasons[("card", "city")]
    assert ("card", "city") in _reasons(_with_block(_sensitive("card.city"), built))
    rows = [{**row, "city": f"town {n % 3}"} for n, row in enumerate(library.cards(MEMBERS))]
    found = library.profile(
        tmp_path,
        _with_block(_sensitive("branch.city"), built),
        library.branches(BRANCHES),
        rows,
    )
    assert "city" not in json.dumps(found.document["tables"]["card"])
    assert "city" not in found.canonical.decode("utf-8")


def test_a_shared_column_the_relationship_does_not_list_is_not_tied():
    built = _with_card_city(library.contract())
    assert set(_reasons(_with_block(_sensitive("branch.city"), built))) == {("branch", "city")}


def test_columns_that_carry_one_shared_attribute_are_withheld_together():
    built = library.contract(related=False)
    for each, column in ((_card(built), "town"), (_branch(built), "city")):
        if each is _card(built):
            each["contract"]["schema"].append({"name": column, "type": "string"})
    _card(built)["contract"]["schema"][-1]["sharedAttribute"] = "place.name"
    _branch(built)["contract"]["schema"][1]["sharedAttribute"] = "place.name"
    reasons = _reasons(_with_block(_sensitive("branch.city"), built))
    assert "branch.city (shared attribute)" in reasons[("card", "town")]
    assert ("branch", "city") in _reasons(_with_block(_sensitive("card.town"), built))


def test_a_shared_attribute_that_differs_is_not_tied():
    built = library.contract(related=False)
    _card(built)["contract"]["schema"].append(
        {"name": "town", "type": "string", "sharedAttribute": "place.other"}
    )
    _branch(built)["contract"]["schema"][1]["sharedAttribute"] = "place.name"
    assert set(_reasons(_with_block(_sensitive("branch.city"), built))) == {("branch", "city")}


def _dependent(both_ways: Any = None) -> Dict[str, Any]:
    dependency: Dict[str, Any] = {"from": ["city"], "to": ["code"]}
    if both_ways is not None:
        dependency["bothWays"] = both_ways
    built = library.contract(branch_columns=[{"name": "code", "type": "string"}])
    _branch(built)["contract"]["invariants"] = [{"id": "code_by_city", "dependency": dependency}]
    return built


def test_a_column_a_dependency_derives_is_withheld_with_the_one_it_comes_from():
    built = _dependent()
    assert (
        "branch.city (dependency)"
        in _reasons(_with_block(_sensitive("branch.city"), built))[("branch", "code")]
    )


def test_a_dependency_ties_back_only_with_both_ways():
    assert ("branch", "city") not in _reasons(_with_block(_sensitive("branch.code"), _dependent()))
    assert ("branch", "city") not in _reasons(
        _with_block(_sensitive("branch.code"), _dependent(False))
    )
    assert ("branch", "city") in _reasons(_with_block(_sensitive("branch.code"), _dependent(True)))


def test_a_relationship_that_names_a_list_is_never_a_crash(tmp_path):
    built = library.contract()
    _card(built)["semantics"]["relationships"][0]["to"] = ["branch"]
    built = _with_block(_sensitive("branch.city"), built)
    assert set(_reasons(built)) == {("branch", "city")}
    result = _profile(tmp_path, built)
    assert [name for _, name, _ in result.relationships_left_out] == ["home_branch"]
    assert "city" not in json.dumps(result.document, default=str)


def test_the_start_of_a_first_version_is_withheld_with_the_validity_window_start():
    built = library.contract()
    _card(built)["contract"]["schema"].append({"name": "first_seen", "type": "date"})
    _card(built)["semantics"]["entities"][0]["lifecycle"] = {"activation": "first_seen"}
    reasons = _reasons(_with_block(_sensitive("card.valid_from"), built))
    assert "card.valid_from (lifecycle)" in reasons[("card", "first_seen")]
    assert ("card", "valid_from") in _reasons(_with_block(_sensitive("card.first_seen"), built))


def _card_derived(expr: str, type_: str = "string") -> Dict[str, Any]:
    built = library.contract()
    _card(built)["contract"]["schema"].append({"name": "home_city", "type": type_})
    _card(built)["contract"]["invariants"] = [
        {"id": "home_city", "derive": "home_city", "expr": expr}
    ]
    return built


@pytest.mark.parametrize(
    "expr,type_",
    [("home_branch.city +", "string"), ("home_branch.city", "integer")],
)
def test_an_expression_that_cannot_be_read_is_withheld_with_a_column_a_relationship_reaches(
    expr, type_
):
    built = _card_derived(expr, type_)
    assert ("card", "home_city") in _reasons(_with_block(_sensitive("branch.city"), built))


def test_a_relationship_named_in_another_unicode_form_still_ties():
    built = _card_derived("café.city")
    relationship = _card(built)["semantics"]["relationships"][0]
    relationship["name"] = "café"
    assert ("card", "home_city") in _reasons(_with_block(_sensitive("branch.city"), built))
    relationship["name"] = "café"
    _card(built)["contract"]["invariants"][0]["expr"] = "café.city"
    assert ("card", "home_city") in _reasons(_with_block(_sensitive("branch.city"), built))


def test_an_expose_left_with_only_columns_the_planner_cannot_read_names_the_privacy_block(
    tmp_path,
):
    built = library.contract(branch_columns=[{"name": "photo", "type": "bytes"}])
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, _with_block(_sensitive("branch.branch_id", "branch.city"), built))
    assert refused.value.event == "profile_no_column_to_profile"
    assert "privacy block" in str(refused.value)
    assert "photo: bytes have no profile domain" in refused.value.context["not profiled"]
