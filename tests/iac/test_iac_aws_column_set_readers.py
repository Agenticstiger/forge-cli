# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column restriction, or a row filter, beside a grant to a set of principals.

Lake Formation unions grants: a role whose own grant excludes a column reads it through a grant
to its whole account, or to a SAML group its people sign in with. Such a contract applied with
exit 0 and withheld nothing. It is refused now where the set's grant still reaches the column
(``iac/column_access.py``), and ``fluid verify`` counts such a live grant too, and one held only
with the grant option (``cli/_verify_lf_columns.py``).
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fluid_build.cli._verify_lf_columns import column_restrictions_dimension
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_notes import governance_notes
from fluid_build.iac.governance_validation import aws_access_warnings, validate_governance
from fluid_build.iac.principals import (
    HOLDS,
    MAY_SHARE,
    MEMBER,
    aws_principal_account,
    aws_principal_may_hold,
    aws_principal_relation,
)
from tests.iac import test_iac_mask_rowfilters_labels as masks
from tests.iac.test_iac_aws_column_restrictions import ANALYST, STEWARD, _contract, _excluded

pytestmark = pytest.mark.unit

ACCOUNT = aws_principal_account(ANALYST) or ""
OTHER = "210987654321"
ROOT = f"arn:aws:iam::{ACCOUNT}:root"
SAML = f"arn:aws:iam::{ACCOUNT}:saml-provider/Okta"
GROUP, PERSON = f"{SAML}:group/analysts", f"{SAML}:user/kim"
EVERYONE = f"{SAML}:group/everyone"
KIM = f"arn:aws:iam::{ACCOUNT}:user/kim"
ORG = "arn:aws:organizations::111122223333:organization/o-abcdefghij"
UNIT = "arn:aws:organizations::111122223333:ou/o-abcdefghij/ou-ab12-11111111"
QUICK = f"arn:aws:quicksight:eu-west-1:{ACCOUNT}:group/default/analysts"
EVERY_SET = [
    ROOT,
    ACCOUNT,
    f"{ACCOUNT}:IAMPrincipals",
    GROUP,
    PERSON,
    ORG,
    UNIT,
    QUICK,
    "IAM_ALLOWED_PRINCIPALS",
]
DENY = [{"principal": ANALYST, "columns": ["msisdn"], "access": "deny"}]


def _beside(principal: str, restrictions: Any = None, **grant: Any) -> Dict[str, Any]:
    """The contract of the column restriction tests, with a read grant to ``principal``."""
    contract = _contract(restrictions=copy.deepcopy(restrictions or DENY))
    grants = contract["exposes"][0]["binding"]["governance"]["lakeFormation"]["grants"]
    grants.append({"principal": principal, "permissions": ["SELECT"], **grant})
    return contract


def _emitted(contract: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    module = get_iac_plugin("aws").emit(contract)
    return {g["principal"]: g for g in module["aws_lakeformation_permissions"].values()}


def _refused(
    contract: Dict[str, Any], says: str = "names a set of principals"
) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as raised:
        get_iac_plugin("aws").emit(contract)
    errors, _ = validate_governance(contract)
    assert any(says in e for e in errors), "fluid validate says it too"
    return raised.value


def _masks_aws(**over: Any) -> Dict[str, Any]:
    """The contract of the row filter tests, a copy: its mapping of principals is shared there."""
    return copy.deepcopy(masks._aws(**over))


# ── who is a set ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("principal", EVERY_SET)
def test_everything_but_one_role_or_user_is_a_set(principal):
    assert aws_principal_may_hold(principal, ANALYST)


@pytest.mark.parametrize(
    "principal",
    [ANALYST, STEWARD, f"arn:aws:iam::{ACCOUNT}:role/service/loader", KIM],
)
def test_one_role_or_user_is_no_set(principal):
    for identity in (ANALYST, GROUP, ROOT, KIM):
        assert not aws_principal_may_hold(principal, identity)


@pytest.mark.parametrize("principal", [ROOT, ACCOUNT, f"{ACCOUNT}:IAMPrincipals", GROUP, PERSON])
def test_a_set_of_one_account_holds_no_principal_of_another(principal):
    for identity in (ANALYST, GROUP, PERSON):
        if identity != principal:
            assert not aws_principal_may_hold(principal, identity.replace(ACCOUNT, OTHER))


@pytest.mark.parametrize(
    "principal, identity, holds",
    [
        (ROOT, GROUP, True),
        (ROOT, PERSON, True),
        (ORG, GROUP, True),
        (EVERYONE, GROUP, True),
        (EVERYONE, PERSON, True),
        (PERSON, GROUP, True),
        (f"{SAML}:user/lee", PERSON, False),
        (f"arn:aws:iam::{ACCOUNT}:saml-provider/Azure:group/everyone", GROUP, False),
        (GROUP, GROUP, False),
    ],
)
def test_whom_a_set_may_hold_of_a_saml_provider(principal, identity, holds):
    """One person can be in two groups of a provider, and signs in through one provider."""
    assert aws_principal_may_hold(principal, identity) is holds


@pytest.mark.parametrize(
    "principal, identity, relation",
    [
        (ROOT, ANALYST, HOLDS),
        (GROUP, ANALYST, HOLDS),
        (ROOT, GROUP, HOLDS),
        (GROUP, ROOT, MEMBER),
        (PERSON, ROOT, MEMBER),
        (f"{ACCOUNT}:IAMPrincipals", ROOT, HOLDS),
        (EVERYONE, GROUP, MAY_SHARE),
        (GROUP, PERSON, MAY_SHARE),
        (STEWARD, GROUP, MAY_SHARE),
        (KIM, GROUP, None),
        (STEWARD, ROOT, MEMBER),
        (KIM, ROOT, MEMBER),
        (STEWARD, ANALYST, None),
        (STEWARD.replace(ACCOUNT, OTHER), ROOT, None),
        (STEWARD.replace(ACCOUNT, OTHER), GROUP, None),
    ],
)
def test_what_one_principal_is_to_another(principal, identity, relation):
    assert aws_principal_relation(principal, identity) == relation


TEMPLATE = "{{ env.AWS_ACCOUNT_ID }}"


def test_a_role_belongs_to_a_whole_account_written_with_a_template():
    role, root = f"arn:aws:iam::{TEMPLATE}:role/analyst", f"arn:aws:iam::{TEMPLATE}:root"
    assert aws_principal_relation(role, root) == MEMBER
    assert aws_principal_relation(ANALYST, root) is None


@pytest.mark.parametrize(
    "principal, identity, holds",
    [
        (f"arn:aws:iam::{TEMPLATE}:root", f"arn:aws:iam::{TEMPLATE}:role/analyst", True),
        (f"arn:aws:iam::{TEMPLATE}:root", "arn:aws:iam::{{ env.ANOTHER }}:role/analyst", False),
        (f"arn:aws:iam::{TEMPLATE}:root", ANALYST, False),
        (f"arn:aws:iam::{TEMPLATE}:role/reader", f"arn:aws:iam::{TEMPLATE}:role/analyst", False),
        ("{{ env.READER_ARN }}", ANALYST, False),
        (f"arn:aws:iam::{ACCOUNT}:{{{{ env.READER }}}}", ANALYST, False),
        (f"arn:aws:iam::{ACCOUNT}:role/{{{{ env.my-role }}}}", ANALYST, False),
        (f"arn:aws:iam::{ACCOUNT}:saml-provider/{{{{ env.IDP }}}}:group/all", ANALYST, True),
        (ROOT, f"arn:aws:iam::{ACCOUNT}:saml-provider/{{{{ env.IDP }}}}:group/all", True),
    ],
)
def test_a_template_is_judged_by_what_it_shows(principal, identity, holds):
    """``fluid validate`` reads ``{{ env.X }}`` as written, and refuses only what every value of
    it would be refused for."""
    assert aws_principal_may_hold(principal, identity) is holds


# ── a denied or masked column ────────────────────────────────────────────


@pytest.mark.parametrize("principal", EVERY_SET)
def test_a_denied_column_the_sets_grant_reaches_is_refused(principal):
    error = _refused(_beside(principal))

    assert error.kind == "column-restriction-unenforceable"
    text = str(error)
    assert f"grants[2] lets {principal} read the table" in text
    assert f"may hold {ANALYST}" in text
    assert "it could still read msisdn through that grant" in text
    saml = principal in (GROUP, PERSON)
    first = "Name every reader of these columns" if saml else "Grant each reader by its own"
    assert error.remediation[0].startswith(first)


def test_a_login_group_beside_a_denied_service_role_and_its_way_out():
    """A sound contract that is refused: a service role is denied, and people come in through a
    group. Whether one of them also has the role is known to the provider only. Naming the group
    as the column's reader is the contract's own word, and goes through."""
    assert _refused(_beside(GROUP)).kind == "column-restriction-unenforceable"

    readers = [{"principal": p, "columns": ["msisdn"], "access": "allow"} for p in (GROUP, STEWARD)]
    contract = _beside(GROUP, DENY + readers)

    grants = _emitted(contract)
    assert "table" in grants[GROUP] and "table" in grants[STEWARD]
    assert _excluded(grants[ANALYST]) == ["msisdn"]
    assert not [e for e in validate_governance(contract)[0] if "set of principals" in e]


def _denied_beside(held: str, principal: str, allow: Sequence[str] = ()) -> Dict[str, Any]:
    """``held`` is denied the column and reads the rest; ``principal`` reads the table."""
    rules = [{"principal": held, "columns": ["msisdn"], "access": "deny"}]
    rules += [{"principal": p, "columns": ["msisdn"], "access": "allow"} for p in allow]
    contract = _contract(restrictions=rules)
    contract["exposes"][0]["binding"]["governance"]["lakeFormation"]["grants"] = [
        {"principal": held, "permissions": ["SELECT"]},
        {"principal": principal, "permissions": ["SELECT"]},
    ]
    return contract


@pytest.mark.parametrize("held", [GROUP, PERSON])
def test_a_denied_saml_principal_beside_its_account_is_refused(held):
    error = _refused(_denied_beside(held, ROOT))
    assert f"grants[1] lets {ROOT} read the table" in str(error) and held in str(error)


def _shared(contract: Dict[str, Any]) -> List[str]:
    errors, warnings = validate_governance(contract)
    assert errors == []
    return [w for w in warnings if "comes in both ways" in w]


def test_two_groups_one_denied_and_one_reading_are_an_ordinary_contract():
    """The deny holds for what the first group was given. Only the identity provider knows who is
    in both, so it is one warning, and the contract applies as written."""
    contract = _denied_beside(GROUP, EVERYONE)

    grants = _emitted(contract)
    assert _excluded(grants[GROUP]) == ["msisdn"] and "table" in grants[EVERYONE]
    (line,) = _shared(contract)
    assert GROUP in line and EVERYONE in line and "msisdn" in line
    assert "Name every reader of these columns with access: allow" in line

    assert _shared(_denied_beside(GROUP, EVERYONE, allow=[EVERYONE])) == []


def test_a_denied_group_beside_a_role_its_people_may_sign_in_with_is_a_warning():
    contract = _denied_beside(GROUP, STEWARD)
    assert "table" in _emitted(contract)[STEWARD]
    (line,) = _shared(contract)
    assert GROUP in line and STEWARD in line
    assert [w for w in aws_access_warnings(contract) if "comes in both ways" in w] == [line]
    assert _shared(_denied_beside(GROUP, STEWARD, allow=[STEWARD])) == []
    assert _shared(_denied_beside(GROUP, KIM)) == []


def test_many_readers_beside_one_denied_group_are_one_line():
    contract = _denied_beside(GROUP, EVERYONE)
    grants = contract["exposes"][0]["binding"]["governance"]["lakeFormation"]["grants"]
    roles = [f"arn:aws:iam::{ACCOUNT}:role/reader-{n}" for n in range(5)]
    grants.extend({"principal": role, "permissions": ["SELECT"]} for role in roles)
    (line,) = _shared(contract)
    assert all(reader in line for reader in (EVERYONE, *roles))


def test_a_denied_account_beside_a_role_of_it_that_reads_is_refused():
    error = _refused(_denied_beside(ROOT, STEWARD), "the whole account it belongs to")
    assert f"grants[1] lets {STEWARD} read msisdn" in str(error)
    assert error.remediation[0] == "Deny each role or user by its own ARN."
    named = _emitted(_denied_beside(ROOT, STEWARD, allow=[STEWARD]))
    assert "table" in named[STEWARD] and _excluded(named[ROOT]) == ["msisdn"]


def test_a_saml_group_whose_name_has_a_space_can_be_named():
    group = f"{SAML}:group/Data Analysts"
    assert "could still read msisdn" in str(_refused(_beside(group)))
    readers = [{"principal": group, "columns": ["msisdn"], "access": "allow"}]
    assert "table" in _emitted(_beside(group, DENY + readers))[group]


@pytest.mark.parametrize(
    "reader", ["{{ env.READER }}", "role/{{ env.READER }}", "role/{{ env.my-role }}"]
)
def test_validate_refuses_no_contract_whose_template_is_one_role(reader):
    contract = _beside(f"arn:aws:iam::{ACCOUNT}:{reader}")
    assert not [e for e in validate_governance(contract)[0] if "set of principals" in e]


def test_an_allow_excludes_the_column_from_a_group_or_account_it_does_not_name():
    readers = [{"principal": STEWARD, "columns": ["msisdn"], "access": "allow"}]
    for principal in (GROUP, ROOT):
        grants = _emitted(_beside(principal, DENY + readers))
        assert _excluded(grants[principal]) == ["msisdn"]


def test_an_allow_that_names_the_account_is_no_way_out():
    """The account holds the denied role, so nothing can keep the column from it."""
    readers = [{"principal": ROOT, "columns": ["msisdn"], "access": "allow"}]
    assert "could still read msisdn" in str(_refused(_beside(ROOT, DENY + readers)))


def test_a_grant_that_does_not_reach_the_column_stays():
    grants = _emitted(_beside(ROOT, columns=["status"]))
    assert grants[ROOT]["table_with_columns"][0]["column_names"] == ["status"]
    assert "could still read msisdn" in str(_refused(_beside(ROOT, columns=["status", "msisdn"])))


def test_a_grant_that_does_not_read_or_is_of_another_account_stays():
    assert ROOT in _emitted(_beside(ROOT, permissions=["DESCRIBE"]))
    other = f"arn:aws:iam::{OTHER}:root"
    assert "table" in _emitted(_beside(other))[other]


def test_a_read_held_only_with_the_grant_option_is_refused():
    contract = _beside(ROOT, permissions=["DESCRIBE"], permissionsWithGrantOption=["SELECT"])
    assert "could still read msisdn" in str(_refused(contract))


def test_a_contract_with_no_restriction_keeps_its_grant_to_the_account():
    contract = _beside(ROOT)
    del contract["exposes"][0]["policy"]
    assert "table" in _emitted(contract)[ROOT]


def test_an_allow_alone_withholds_nothing_from_an_identity():
    """No one is denied: the set's grant excludes the column, as before."""
    readers = [{"principal": STEWARD, "columns": ["msisdn"], "access": "allow"}]
    grants = _emitted(_beside(ROOT, readers))
    assert _excluded(grants[ROOT]) == _excluded(grants[ANALYST]) == ["msisdn"]


@pytest.mark.parametrize("principal", [ROOT, GROUP])
def test_a_masked_column_is_refused_as_a_denied_one(principal):
    """The reader could go past its masked view to the table."""
    restrictions = [
        {"principal": ANALYST, "columns": ["msisdn"], "access": "mask", "mask": "last_four"}
    ]
    assert "could still read msisdn" in str(_refused(_beside(principal, restrictions)))


# ── a row filter ─────────────────────────────────────────────────────────


def test_a_row_filter_of_a_saml_group_beside_its_account_is_refused():
    contract = _masks_aws(row_filters=[masks.CONSENT], masked_views=False)
    binding = contract["exposes"][0]["binding"]
    binding["principals"][masks.CONSENT["principal"]] = GROUP
    grants = binding["governance"]["lakeFormation"]["grants"]
    grants.append({"principal": GROUP, "permissions": ["SELECT"]})
    assert not [e for e in validate_governance(contract)[0] if "set of principals" in e]

    grants.append({"principal": ROOT, "permissions": ["SELECT"]})

    assert "it could still read every row" in str(_refused(contract))


@pytest.mark.parametrize("principal", [GROUP, PERSON, ROOT])
def test_a_row_filter_beside_a_set_is_refused(principal):
    contract = _masks_aws(row_filters=[masks.CONSENT], masked_views=False)
    grants = contract["exposes"][0]["binding"]["governance"]["lakeFormation"]["grants"]
    grants.append({"principal": principal, "permissions": ["SELECT"]})

    error = _refused(contract)

    assert error.kind == "row-filter-unenforceable"
    assert "it could still read every row through that grant" in str(error)
    way = "Grant each reader by its own" if principal == ROOT else "Give it a row filter of its own"
    assert error.remediation[0].startswith(way)


def _filtered(contract_filters: List[Dict[str, Any]], readers: Sequence[str]) -> Dict[str, Any]:
    contract = _masks_aws(row_filters=contract_filters, masked_views=False)
    binding = contract["exposes"][0]["binding"]
    binding.pop("principals", None)
    grants = [{"principal": p, "permissions": ["SELECT"]} for p in readers]
    binding["governance"]["lakeFormation"]["grants"] = grants
    contract["exposes"][0]["policy"]["authz"].pop("columnRestrictions", None)
    return contract


def _filter(principal: str, where: str) -> Dict[str, Any]:
    return {"principal": principal, "name": f"f{abs(hash(principal)) % 1000}", "where": where}


HERE, THERE = "consent = true", "consent = false"


def test_a_set_with_another_filter_opens_its_rows_to_the_filtered_role():
    """Lake Formation unions the two: the role would read the rows of either."""
    both = [ANALYST, ROOT]
    error = _refused(_filtered([_filter(ANALYST, HERE), _filter(ROOT, THERE)], both))
    assert f"could still read the rows that {ROOT} reads" in str(error)
    assert _emitted(_filtered([_filter(ANALYST, HERE), _filter(ROOT, HERE)], both))


def test_a_group_with_a_filter_of_its_own_is_the_contracts_word():
    contract = _filtered([_filter(ANALYST, HERE), _filter(GROUP, THERE)], [ANALYST, GROUP])
    assert _emitted(contract) and _shared(contract) == []


def test_a_filtered_account_beside_a_role_of_it_is_refused():
    contract = _filtered([_filter(ROOT, HERE)], [ROOT, STEWARD])
    assert "read every row" in str(_refused(contract, "the filter names the whole account"))


def test_an_unfiltered_group_beside_a_filtered_one_is_a_warning_with_a_way_out():
    (line,) = _shared(_filtered([_filter(GROUP, HERE)], [GROUP, EVERYONE]))
    assert GROUP in line and EVERYONE in line and "every row" in line
    assert "give each a row filter of its own" in line
    own = _filtered([_filter(GROUP, HERE), _filter(EVERYONE, THERE)], [GROUP, EVERYONE])
    assert _shared(own) == []


def test_a_role_beside_a_filtered_group_is_a_note_that_strict_does_not_count():
    """A role that writes cannot take a filter, so a warning would stop it for good."""
    contract = _filtered([_filter(GROUP, HERE)], [GROUP, STEWARD, ANALYST])
    assert _shared(contract) == []
    (note,) = [n for n in governance_notes(contract) if "comes in both ways" in n]
    assert GROUP in note and STEWARD in note and ANALYST in note


# ── fluid verify ─────────────────────────────────────────────────────────


class _Lf:
    def __init__(self, entries: List[Dict[str, Any]]) -> None:
        self.entries = entries

    def list_permissions(self, **kwargs: Any) -> Dict[str, Any]:
        return {"PrincipalResourcePermissions": self.entries if kwargs else []}


def _entry(
    principal: str,
    *,
    permissions: Sequence[str] = ("SELECT",),
    option: Sequence[str] = (),
    excluded: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    location = _contract()["exposes"][0]["binding"]["location"]
    table = {"DatabaseName": location["database"], "Name": location["table"]}
    resource: Dict[str, Any] = {"Table": table}
    if excluded is not None:
        wildcard = {"ColumnWildcard": {"ExcludedColumnNames": list(excluded)}}
        resource = {"TableWithColumns": {**table, **wildcard}}
    return {
        "Principal": {"DataLakePrincipalIdentifier": principal},
        "Resource": resource,
        "Permissions": list(permissions),
        "PermissionsWithGrantOption": list(option),
    }


def _verified(*entries: Dict[str, Any], restrictions: Any = None) -> Optional[Dict[str, Any]]:
    contract = _contract(restrictions=copy.deepcopy(DENY if restrictions is None else restrictions))
    (expose,) = contract["exposes"]
    applied = [_entry(STEWARD), _entry(ANALYST, excluded=["msisdn"])]
    return column_restrictions_dimension(
        "x",
        expose,
        expose["binding"],
        region="eu-west-1",
        factory=lambda _service, _region: _Lf([*applied, *entries]),
    )


def test_verify_passes_what_the_contract_applied():
    assert _verified()["status"] == "pass"


def test_verify_counts_a_read_held_only_with_the_grant_option():
    found = _verified(_entry(ANALYST, permissions=["DESCRIBE"], option=["SELECT"]))
    assert found["status"] == "fail"
    assert f"{ANALYST} can read msisdn" in found["message"]


@pytest.mark.parametrize("name", ["data/{}", "{}"], ids=["with its path", "in another case"])
def test_verify_knows_a_role_by_any_spelling_of_its_arn(name):
    """IAM keeps one role per name, whatever its path and case, and Lake Formation lists the real
    ARN. The contract may name the role without the path."""
    head, _, role = ANALYST.rpartition("/")
    holder = f"{head}/{name.format(role.upper())}"
    found = _verified(_entry(holder))
    assert found["status"] == "fail"
    assert f"{ANALYST} ({holder}) can read msisdn" in found["message"]
    assert _verified(_entry(holder, excluded=["msisdn"]))["status"] == "pass"


@pytest.mark.parametrize("holder", [ACCOUNT, f"{ACCOUNT}:IAMPrincipals", GROUP])
def test_verify_names_a_grant_to_a_set_made_outside_the_contract(holder):
    found = _verified(_entry(holder))
    assert found["status"] == "fail"
    assert f"the grant to {holder} may reach further than the contract" in found["message"]
    assert f"{ANALYST} could still read msisdn" in found["message"]
    assert "aws lakeformation revoke-permissions" in found["message"]


CENTER = "arn:aws:identitystore:::group/11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize(
    "entry",
    [
        lambda: _entry(ORG),
        lambda: _entry(QUICK),
        lambda: _entry(CENTER),
        lambda: {**_entry(f"{ACCOUNT}:IAMPrincipals"), "Condition": {"Expression": "a == b"}},
    ],
    ids=["organization", "Quick Suite", "Identity Center", "condition"],
)
def test_verify_does_not_fail_on_what_it_cannot_judge(entry):
    """The contract has no way to name these, so revoking would be the only answer to a failure."""
    found = _verified(entry())
    assert found["status"] == "warn"
    assert "it could not be judged" in found["message"] and "revoke" not in found["message"]
    assert "no principal the contract names can read" in found["message"]


def test_verify_notes_two_groups_one_person_can_be_in():
    contract = _denied_beside(GROUP, EVERYONE)
    (expose,) = contract["exposes"]
    live = [_entry(GROUP, excluded=["msisdn"]), _entry(EVERYONE)]
    found = column_restrictions_dimension(
        "x", expose, expose["binding"], region="eu-west-1", factory=lambda *_a: _Lf(live)
    )
    assert found["status"] == "warn"
    assert "a person who comes in both ways" in found["message"]


def test_verify_names_a_grant_once_for_all_it_may_hold():
    deny = [{"principal": p, "columns": ["msisdn"], "access": "deny"} for p in (ANALYST, STEWARD)]
    found = _verified(_entry(ACCOUNT), _entry(ACCOUNT), restrictions=deny)
    assert found["message"].count(f"the grant to {ACCOUNT} ") == 1
    assert f"{ANALYST} could still read msisdn and {STEWARD} could still" in found["message"]


def test_verify_names_a_group_that_reads_too_much_itself_once():
    """An allow list leaves it out of one column: that is said by name. Another column, denied to
    a role it may hold, is said too, and not only once the first is repaired."""
    rules = [
        {"principal": STEWARD, "columns": ["msisdn"], "access": "allow"},
        {"principal": ANALYST, "columns": ["customer_id"], "access": "deny"},
        {"principal": GROUP, "columns": ["customer_id"], "access": "allow"},
        {"principal": STEWARD, "columns": ["customer_id"], "access": "allow"},
    ]
    contract = _beside(GROUP, rules)
    (expose,) = contract["exposes"]
    live = [_entry(STEWARD), _entry(ANALYST, excluded=["msisdn", "customer_id"]), _entry(GROUP)]
    found = column_restrictions_dimension(
        "x", expose, expose["binding"], region="eu-west-1", factory=lambda *_a: _Lf(live)
    )
    assert found["status"] == "fail"
    assert found["message"].count(GROUP) == 1 and f"{GROUP} can read msisdn" in found["message"]


def test_verify_gives_a_role_of_a_denied_account_both_ways():
    """It may be the role that builds the table, which a revoked grant would stop."""
    contract = _denied_beside(ROOT, GROUP, allow=[GROUP])
    (expose,) = contract["exposes"]
    live = [_entry(ROOT, excluded=["msisdn"]), _entry(GROUP), _entry(STEWARD)]
    found = column_restrictions_dimension(
        "x", expose, expose["binding"], region="eu-west-1", factory=lambda *_a: _Lf(live)
    )
    assert found["status"] == "fail"
    assert f"the grant to {STEWARD} " in found["message"]
    assert "if it may read the column, name it with access: allow" in found["message"]
    assert f"the grant to {GROUP} " not in found["message"]


def test_the_note_is_printed_and_fails_nothing(capsys):
    from fluid_build.cli.verify import _render_restriction_notes

    _render_restriction_notes(_verified(_entry(ORG)))
    assert "could not be judged" in " ".join(capsys.readouterr().out.split())
    _render_restriction_notes(_verified())
    _render_restriction_notes(None)
    assert capsys.readouterr().out == ""


def test_verify_sees_the_reader_an_allow_list_leaves_out():
    """No one is denied: the analyst's grant excludes the column, and the account's does not."""
    allow = [{"principal": STEWARD, "columns": ["msisdn"], "access": "allow"}]
    assert _verified(restrictions=allow)["status"] == "pass"
    found = _verified(_entry(ACCOUNT), restrictions=allow)
    assert found["status"] == "fail"
    assert f"{ANALYST} could still read msisdn" in found["message"]


def test_verify_sees_a_masked_column():
    mask = [{"principal": ANALYST, "columns": ["msisdn"], "access": "mask", "mask": "nullify"}]
    assert "could still read msisdn" in _verified(_entry(ACCOUNT), restrictions=mask)["message"]


def test_verify_reads_odd_entries_without_an_error():
    odd = [{}, {"Principal": None, "Resource": None}, {"Principal": {}, "Permissions": None}]
    assert _verified(*odd, {**_entry(ACCOUNT), "Resource": {"Catalog": {}}})["status"] == "pass"


def test_verify_passes_a_set_that_does_not_reach_the_column():
    assert _verified(_entry(ACCOUNT, excluded=["msisdn"]))["status"] == "pass"
    assert _verified(_entry(ACCOUNT, permissions=["DESCRIBE"]))["status"] == "pass"
    assert _verified(_entry(OTHER))["status"] == "pass"


def test_verify_passes_a_group_the_contract_names_as_the_columns_reader():
    allow = [{"principal": p, "columns": ["msisdn"], "access": "allow"} for p in (GROUP, STEWARD)]
    assert _verified(_entry(GROUP), restrictions=DENY + allow)["status"] == "pass"


def test_verify_says_once_how_to_take_back_the_default_grant_to_every_iam_principal():
    """Lake Formation gives it on each new table in many accounts. It failed before too."""
    found = _verified(_entry("IAM_ALLOWED_PRINCIPALS", permissions=["ALL"]))
    assert found["status"] == "fail"
    assert found["message"].count("IAM_ALLOWED_PRINCIPALS") == 1
    assert "aws lakeformation revoke-permissions" in found["message"]
    assert "also cuts off everyone who reads or writes the table through IAM" in found["message"]


def test_verify_is_quiet_on_a_table_without_a_restriction():
    contract = _contract()
    (expose,) = contract["exposes"]
    entries = [_entry("IAM_ALLOWED_PRINCIPALS", permissions=["ALL"]), _entry(ACCOUNT)]
    found = column_restrictions_dimension(
        "x", expose, expose["binding"], region="eu-west-1", factory=lambda *_a: _Lf(entries)
    )
    assert found is None
