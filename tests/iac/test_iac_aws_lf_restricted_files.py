# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A reader that the contract withholds something from does not read the files from S3.

The bucket policy beside the Lake Formation grants (``aws._lf_bucket_policies``), the data-loss
gate on its removal, and ``fluid verify`` on the live one. What ``tofu`` makes of the module:
``test_iac_lakeformation_bucket_policy_restricted_plan.py``.
"""

from __future__ import annotations

import json
import random
from fnmatch import fnmatchcase
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._verify_lf_files import restricted_files_dimension
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_notes import governance_notes
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.providers.aws_lf_files import lost_denies, removed_reader_policies

pytestmark = pytest.mark.unit

HOME = "arn:aws:iam::123456789012:role/steward"
OTHER = "arn:aws:iam::222222222222:role/reader"
FREE = "arn:aws:iam::333333333333:role/reader"
OTHER_ACCOUNT = "arn:aws:iam::222222222222:root"
BUCKET = "library-lake"
DENY = {"columnRestrictions": [{"principal": OTHER, "columns": ["email"], "access": "deny"}]}
ROWS = {"rowFilters": [{"principal": OTHER, "name": "eu_only", "where": "region = 'EU'"}]}


def _expose(
    grants: Sequence[Any],
    authz: Optional[Dict[str, Any]] = None,
    *,
    table: str = "loans",
    path: Optional[str] = "loans/",
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    listed = [
        {"principal": g, "permissions": ["SELECT"]} if isinstance(g, str) else g for g in grants
    ]
    lake: Dict[str, Any] = {"registerLocation": True, "grants": listed}
    if mode is not None:
        lake["bucketPolicy"] = mode
    expose: Dict[str, Any] = {
        "exposeId": table,
        "binding": {
            "platform": "aws",
            "format": "parquet",
            "location": {"bucket": BUCKET, "path": path, "database": "library", "table": table},
            "governance": {"lakeFormation": lake},
        },
        "contract": {"schema": [{"name": n, "type": "string"} for n in ("id", "email", "region")]},
    }
    if path is None:
        del expose["binding"]["location"]["path"]
    if authz:
        expose["policy"] = {"authz": authz}
    return expose


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {"fluidVersion": "0.7.7", "id": "library.loans", "exposes": list(exposes)}


def _document(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The object statements the module could write, one for each grantee, as S3 keeps them."""
    plugin = get_iac_plugin("aws")
    data = plugin.emit_data(contract)
    plugin.emit(contract)
    arns = {key: body["arn"] for key, body in (data.get("aws_arn") or {}).items()}
    return [
        {**_allow(arn), "Resource": block["content"]["resources"]}
        for body in (data.get("aws_iam_policy_document") or {}).values()
        for block in body["dynamic"]["statement"]
        if block["content"]["actions"] == ["s3:GetObject"]
        for key, arn in arns.items()
        if any(f"data.aws_arn.{key}{end}" in str(block["for_each"]) for end in "],")
    ]


def _statements(contract: Dict[str, Any]) -> List[str]:
    """``<principal> <object ARN>`` of each of them."""
    return sorted(
        f"{one['Principal']['AWS']} {resource}"
        for one in _document(contract)
        for resource in one["Resource"]
    )


LOANS = f"arn:aws:s3:::{BUCKET}/loans/*"


@pytest.mark.parametrize(
    "grants, authz",
    [
        ([OTHER, FREE], DENY),
        ([OTHER, FREE], ROWS),
        (
            [{"principal": OTHER, "permissions": ["SELECT"], "excludedColumns": ["email"]}, FREE],
            None,
        ),
        ([{"principal": OTHER, "permissions": ["SELECT"], "columns": ["id"]}, FREE], None),
        ([{"principal": OTHER, "permissions": ["DESCRIBE"]}, FREE], None),
        ([{"principal": OTHER, "permissions": ["DESCRIBE"]}, FREE], DENY),
    ],
    ids=["deny", "rows", "excluded by hand", "a list of columns", "describe only", "denied"],
)
def test_a_restricted_reader_gets_no_statement_and_a_free_one_keeps_its(grants, authz):
    assert _statements(_contract(_expose(grants, authz))) == [f"{FREE} {LOANS}"]


def _filtered(grants: Sequence[Any], *, mode: Optional[str] = None, **row_filter: Any) -> Any:
    """``_expose`` with ``governance.lakeFormation.rowFilter``, which names no reader."""
    expose = _expose(grants, mode=mode)
    lake = expose["binding"]["governance"]["lakeFormation"]
    lake["rowFilter"] = {"name": "eu_only", "rowExpression": "region = 'EU'", **row_filter}
    return expose


@pytest.mark.parametrize(
    "row_filter",
    [
        {},
        {"allColumns": True},
        {"rowExpression": "ALL", "excludedColumnNames": ["email"]},
        {"rowExpression": "ALL", "columnNames": ["id"]},
    ],
    ids=["rows", "rows, all columns", "a column left out", "a list of columns"],
)
def test_a_filter_on_the_whole_table_keeps_the_files_from_every_reader(row_filter):
    """It is for all reads of the table, so nobody reads the objects past it."""
    expose = _filtered([OTHER, FREE], **row_filter)
    assert _statements(_contract(expose)) == []
    assert _verified_as(expose, [_allow(OTHER)])["status"] == "fail"
    with pytest.raises(UnsupportedBindingError, match="all-grantees"):
        get_iac_plugin("aws").emit(_contract(_filtered([OTHER], mode="all-grantees", **row_filter)))


@pytest.mark.parametrize("row_filter", [{}, {"allColumns": True}], ids=["alone", "all columns"])
@pytest.mark.parametrize("every_row", ["ALL", " all "])
def test_a_filter_that_lets_everything_through_keeps_nothing(row_filter, every_row):
    expose = _filtered([OTHER, FREE], rowExpression=every_row, **row_filter)
    assert _statements(_contract(expose)) == [f"{OTHER} {LOANS}", f"{FREE} {LOANS}"]


def test_a_contract_without_a_restriction_is_as_before():
    assert _statements(_contract(_expose([OTHER, FREE]))) == [f"{OTHER} {LOANS}", f"{FREE} {LOANS}"]


def test_the_last_reader_restricted_leaves_no_policy():
    contract = _contract(_expose([HOME, OTHER], {**DENY}))
    assert _statements(contract) == [f"{HOME} {LOANS}"]  # dropped at plan time: the same account
    alone = _contract(_expose([OTHER], ROWS))
    assert _statements(alone) == []
    assert "aws_s3_bucket_policy" not in get_iac_plugin("aws").emit(alone)


@pytest.mark.parametrize(
    "path, reads",
    [("loans/open/", False), ("", False), ("fines/", True)],
    ids=["below it", "the whole bucket", "beside it"],
)
def test_another_expose_over_the_same_files_does_not_open_them(path, reads):
    """The statement of the free expose would reach the restricted one's objects."""
    fines = _expose([OTHER], table="fines", path=path)
    found = _statements(_contract(_expose([OTHER], DENY), fines))
    assert found == ([f"{OTHER} arn:aws:s3:::{BUCKET}/fines/*"] if reads else [])


def test_a_whole_account_that_holds_a_restricted_reader_does_not_get_them_either():
    fines = _expose([OTHER_ACCOUNT], table="fines", path="")
    assert _statements(_contract(_expose([OTHER], DENY), fines)) == []


def test_all_grantees_beside_a_restricted_reader_is_refused():
    contract = _contract(_expose([HOME, OTHER], DENY, mode="all-grantees"))
    with pytest.raises(UnsupportedBindingError) as raised:
        get_iac_plugin("aws").emit(contract)
    assert raised.value.kind == "lakeformation-bucket-policy"
    assert OTHER in str(raised.value) and "straight from S3" in str(raised.value)
    errors, _ = validate_governance(contract)
    assert any("'all-grantees'" in e for e in errors), errors
    free = _contract(_expose([HOME, OTHER], mode="all-grantees"))
    assert validate_governance(free)[0] == [] and get_iac_plugin("aws").emit(free)


def test_the_buckets_key_follows_the_same_readers():
    def key_readers(authz: Any) -> str:
        expose = _expose([OTHER, FREE], authz)
        expose["binding"]["encryption"] = {"kms": "product"}
        data = get_iac_plugin("aws").emit_data(_contract(expose))
        documents = {k: v for k, v in data["aws_iam_policy_document"].items() if "bucket" not in k}
        assert documents, "the key has a policy document of its own"
        text = json.dumps(documents, default=str)
        used = [
            body["arn"] for key, body in data["aws_arn"].items() if f"data.aws_arn.{key}" in text
        ]
        return " ".join([text, *used])

    assert OTHER in key_readers(None) and FREE in key_readers(None)
    assert OTHER not in key_readers(DENY) and FREE in key_readers(DENY)


ALLOW = {"columnRestrictions": [{"principal": FREE, "columns": ["email"], "access": "allow"}]}
WHOLE = {
    "columnRestrictions": [{"principal": OTHER_ACCOUNT, "columns": ["email"], "access": "deny"}]
}


WHOLE_ROWS = {
    "rowFilters": [{"principal": OTHER_ACCOUNT, "name": "eu_only", "where": "region = 'EU'"}]
}


@pytest.mark.parametrize(
    "authz, principal",
    [
        (DENY, OTHER),
        (ROWS, OTHER),
        (DENY, OTHER_ACCOUNT),
        (ROWS, OTHER_ACCOUNT),
        (WHOLE_ROWS, OTHER),
        (WHOLE, OTHER),
        (ALLOW, OTHER),
    ],
    ids=[
        "denied",
        "filtered",
        "its account",
        "its account, rows",
        "a filtered account",
        "a denied account",
        "not listed",
    ],
)
@pytest.mark.parametrize("path", ["loans/", "", "loans/open/"], ids=["same", "bucket", "below"])
def test_a_reader_kept_from_a_table_that_does_not_grant_it(authz, principal, path):
    """Another table lies on the same files. The restricted one grants the reader nothing, but
    for a row filter, which needs a grant to narrow."""
    other = _expose([principal], table="open_loans", path=path)
    filtered = [flt["principal"] for flt in authz.get("rowFilters", ())]
    contract = _contract(_expose([FREE, *filtered], authz), other)
    assert _statements(contract) == [f"{FREE} {LOANS}"]
    other["binding"]["governance"]["lakeFormation"]["bucketPolicy"] = "all-grantees"
    contract["exposes"][0]["binding"]["governance"]["lakeFormation"]["bucketPolicy"] = "none"
    with pytest.raises(UnsupportedBindingError) as raised:
        get_iac_plugin("aws").emit(contract)
    assert raised.value.kind == "lakeformation-bucket-policy"


@pytest.mark.parametrize("by_hand", [{"columns": ["id"]}, {"excludedColumns": ["email"]}])
def test_a_role_of_an_account_that_is_granted_a_part(by_hand):
    """Kept from the files through another table on them, but not where the same table grants the
    role the whole of itself."""
    part = {"principal": OTHER_ACCOUNT, "permissions": ["SELECT"], **by_hand}
    other = _expose([OTHER], table="open_loans")
    assert _statements(_contract(_expose([part]), other)) == []
    assert _statements(_contract(_expose([part, OTHER]))) == [f"{OTHER} {LOANS}"]


def test_an_allow_list_that_names_nobody_here_closes_the_column():
    authz = {
        "columnRestrictions": [{"principal": "auditors", "columns": ["email"], "access": "allow"}]
    }
    ours = _expose([HOME], authz)
    ours["binding"]["principals"] = {"auditors": []}
    ours["binding"].setdefault("governance", {})
    contract = _contract(ours, _expose([OTHER], table="open_loans"))
    assert _statements(contract) == []


def test_two_grants_of_one_reader_count_together():
    describe = {"principal": OTHER, "permissions": ["DESCRIBE"]}
    assert _statements(_contract(_expose([describe, OTHER]))) == [f"{OTHER} {LOANS}"] * 2
    assert get_iac_plugin("aws").emit(_contract(_expose([describe, OTHER], mode="all-grantees")))


def test_a_describe_only_role_does_not_take_its_accounts_right():
    describe = {"principal": OTHER, "permissions": ["DESCRIBE"]}
    assert _statements(_contract(_expose([describe, OTHER_ACCOUNT]))) == [
        f"{OTHER_ACCOUNT} {LOANS}"
    ]


def test_the_fallback_bucket_is_the_same_by_its_name():
    unnamed = _expose([FREE], DENY)
    del unnamed["binding"]["location"]["bucket"]
    named = _expose([OTHER], table="open_loans")
    named["binding"]["location"]["bucket"] = "123456789012-fluid-data"
    assert not any(line.startswith(OTHER) for line in _statements(_contract(unnamed, named)))


def test_validate_leaves_what_it_cannot_resolve_yet_to_the_plan():
    """A bucket from the environment, in a shared pool; and two of them are not one bucket."""
    pool = _expose([OTHER, FREE], DENY)
    pool["binding"]["location"]["bucket"] = "{{ env.NOT_SET_LAKE }}"
    contract = {**_contract(pool), "packaging": {"mode": "shared-pool"}}
    validate_governance(contract)
    one = _expose([OTHER], mode="none")
    two = _expose([FREE], table="fines", path="fines/")
    three = _expose([HOME], table="fees", path="fees/", mode="all-grantees")
    two["binding"]["location"]["bucket"] = "{{ env.NOT_SET_A }}"
    three["binding"]["location"]["bucket"] = "{{ env.NOT_SET_B }}"
    assert validate_governance(_contract(one, two, three))[0] == []


def test_validate_does_not_ask_a_contract_of_another_cloud(monkeypatch):
    from fluid_build.iac.providers import aws

    def _asked(*_a: Any) -> None:
        raise AssertionError("asked")

    monkeypatch.setattr(aws, "_lf_bucket_policies", _asked)
    aws.refuse_bucket_policies({"exposes": [{"binding": {"platform": "gcp"}}], "packaging": 7})


# ── the place of the table, and no other ─────────────────────────────────


def _at(*paths: str) -> List[str]:
    return [f"arn:aws:s3:::{BUCKET}/{path}" for path in paths]


@pytest.mark.parametrize(
    "path, objects",
    [
        (None, ["library/loans/*"]),
        ("", ["*"]),
        ("loans/", ["loans/*"]),
        ("/loans/", ["loans/*"]),
        ("loans", ["loans", "loans/*"]),
        ("lake/loans.parquet", ["lake/loans.parquet", "lake/loans.parquet/*"]),
        ("loans//", ["loans/*"]),
        ("loans/*.parquet", ["loans/*.parquet*"]),
    ],
    ids=[
        "no path",
        "the root",
        "a folder",
        "from the root",
        "no slash",
        "one file",
        "two slashes",
        "a wildcard",
    ],
)
def test_the_statement_names_the_place_of_the_glue_table(path, objects):
    contract = _contract(_expose([OTHER], path=path))
    assert _statements(contract) == sorted(f"{OTHER} {arn}" for arn in _at(*objects))
    (table,) = get_iac_plugin("aws").emit(contract)["aws_glue_catalog_table"].values()
    place = str(table["storage_descriptor"]["location"]).replace("s3://", "arn:aws:s3:::")
    if path not in ("loans/*.parquet", "loans//"):
        folder = place if place.endswith("/") else f"{place}/"
        assert f"{OTHER} {folder}*" in _statements(contract)


def test_an_iceberg_table_has_its_files_below_the_place_it_keeps():
    expose = _expose([OTHER], path="loans//")
    expose["binding"]["format"] = "iceberg"
    contract = _contract(expose)
    (table,) = get_iac_plugin("aws").emit(contract)["aws_glue_catalog_table"].values()
    assert table["storage_descriptor"]["location"] == f"s3://{BUCKET}/loans"
    assert _statements(contract) == [f"{OTHER} {LOANS}"]


def _on_the_database(
    grants: Sequence[Any], path: Optional[str], mode: Any = None
) -> Dict[str, Any]:
    expose = _expose(grants, table="library_database", path=path, mode=mode)
    del expose["binding"]["location"]["table"]
    return expose


@pytest.mark.parametrize("path", [None, "", "loans/"])
@pytest.mark.parametrize("mode", [None, "all-grantees"])
def test_a_grant_on_the_database_neither_opens_files_nor_takes_a_tables_away(path, mode):
    browse = _on_the_database([{"principal": OTHER, "permissions": ["DESCRIBE"]}], path, mode)
    assert _statements(_contract(browse)) == []
    assert "aws_s3_bucket_policy" not in get_iac_plugin("aws").emit(_contract(browse))
    both = _contract(browse, _expose([OTHER], mode=mode))
    if mode:
        assert OTHER in str(get_iac_plugin("aws").emit(both)["aws_s3_bucket_policy"])
        assert validate_governance(both)[0] == []
    else:
        assert _statements(both) == [f"{OTHER} {LOANS}"]


def test_all_grantees_names_the_same_objects():
    contract = _contract(_expose([OTHER], path="loans", mode="all-grantees"))
    (policy,) = get_iac_plugin("aws").emit(contract)["aws_s3_bucket_policy"].values()
    (get,) = [
        one
        for one in json.loads(policy["policy"])["Statement"]
        if one["Action"] == ["s3:GetObject"]
    ]
    assert get["Resource"] == _at("loans/*", "loans")


@pytest.mark.parametrize("path", ["loans", None], ids=["no slash", "no path"])
@pytest.mark.parametrize("mode", [None, "all-grantees"])
def test_a_table_beside_it_with_a_like_name_stays_open(path, mode):
    ours = _expose([OTHER, FREE], DENY, path=path, mode=mode and "none")
    beside = _expose([OTHER], table="loans_archive", path="loans_archive/", mode=mode)
    contract = _contract(ours, beside)
    if mode:
        assert validate_governance(contract)[0] == []
        assert "aws_s3_bucket_policy" in get_iac_plugin("aws").emit(contract)
    else:
        assert f"{OTHER} {_at('loans_archive/*')[0]}" in _statements(contract)
        assert sum(OTHER in line for line in _statements(contract)) == 1


def test_verify_tells_a_like_name_and_a_missing_path_apart():
    ours = _expose([FREE], DENY, path="loans")
    look = lambda *paths: _verified_as(ours, [{**_allow(), "Resource": _at(*paths)}])  # noqa: E731
    assert look("loans_archive/*")["status"] == "pass"
    assert (
        look("loans/*")["status"] == look("loans")["status"] == look("loans*")["status"] == "fail"
    )
    assert look("loans/*/day.parquet")["status"] == "warn"
    wild = _expose([FREE], DENY, path="loans/*.parquet")
    for resource, status in (
        ("loans/*.parquet*", "fail"),  # as an earlier forge wrote it
        ("loans/2026/*", "fail"),
        ("loans_archive/*", "pass"),
        ("*.parquet", "warn"),
    ):
        live = [{**_allow(), "Resource": _at(resource)}]
        assert _verified_as(wild, live)["status"] == status, resource
    default = _expose([FREE], DENY, path=None)
    fines = [{**_allow(), "Resource": _at("fines/*")}]
    assert _verified_as(default, fines)["status"] == "pass"
    assert _verified_as(default, [{**_allow(), "Resource": _at("library/*")}])["status"] == "fail"


#: Places of a table: missing, the root, nested, beginning alike, with and without a slash.
PLACES = [
    None,
    "",
    "loans",
    "loans/",
    "loans_archive/",
    "loans_archive",
    "loans/open/",
    "loans/open",
    "loans/opened/",
    "fines/",
    "library",
    "library/table1/",
    "library/table",
]
THIRD = "arn:aws:iam::444444444444:role/reader"


def _own_place(table: str, path: Optional[str]) -> str:
    return f"library/{table}/" if path is None else path


def _holds(place: str, key: str) -> bool:
    """Whether the object ``key`` is one of the table at ``place``: written here on its own."""
    if place == "":
        return True
    if key == place:
        return not place.endswith("/")
    return key.startswith(place if place.endswith("/") else f"{place}/")


def _generated(dice: random.Random) -> List[Dict[str, Any]]:
    """Two to four tables: ``{table, path, whole, less, expose}`` with who reads what of each."""
    tables = []
    for number in range(dice.randint(2, 4)):
        path = dice.choice(PLACES)
        if number > 1 and dice.random() < 0.5:  # the right to browse the database
            who = [{"principal": one, "permissions": ["DESCRIBE"]} for one in (OTHER, FREE)]
            nobody: Dict[str, Any] = {"place": "a database", "whole": set(), "less": set()}
            tables.append({**nobody, "expose": _on_the_database(who, path)})
            continue
        rights = {
            who: dice.choice(["whole", "whole", "less", "none"]) for who in (OTHER, FREE, THIRD)
        }
        less = [who for who, right in rights.items() if right == "less"]
        kind = dice.choice(["deny", "rows", "by hand", "describe", "not granted"])
        grants: List[Any] = [HOME, *(who for who, right in rights.items() if right == "whole")]
        authz: Dict[str, Any] = {}
        if kind in ("deny", "rows"):
            grants += less
        if kind in ("deny", "not granted") and less:
            authz["columnRestrictions"] = [
                {"principal": who, "columns": ["email"], "access": "deny"} for who in less
            ]
        if kind == "rows" and less:
            authz["rowFilters"] = [
                {"principal": who, "name": f"eu_{i}", "where": "region = 'EU'"}
                for i, who in enumerate(less)
            ]
        if kind == "by hand":
            cut = {"permissions": ["SELECT"], "excludedColumns": ["email"]}
            grants += [{"principal": who, **cut} for who in less]
        if kind == "describe":
            grants += [{"principal": who, "permissions": ["DESCRIBE"]} for who in less]
        table = f"table{number}"
        tables.append(
            {
                "place": _own_place(table, path),
                "whole": {who for who, right in rights.items() if right == "whole"},
                "less": set(less),
                "expose": _expose(grants, authz, table=table, path=path),
            }
        )
    return tables


def test_generated_contracts_open_what_they_grant_and_nothing_else():
    """(a) A statement reaches only files of a table that grants its reader the whole of it, and
    none of a table that keeps something from that reader. (b) A reader of a whole table has a
    statement for all of its files, unless such a table shares files with it. (c) ``fluid
    verify`` passes the policy, and fails it with a statement for one who is kept out."""
    dice = random.Random(20261225)
    keys = {"elsewhere/a", "loansx/a", "loans_archived/a", "library/a", "library/table11/a"}
    for place in (_own_place(f"table{n}", path) for path in PLACES for n in range(4)):
        keys |= {place.rstrip("/") or "a", f"{place.rstrip('/')}/a".lstrip("/")}
    seen = {"statement": 0, "kept out": 0, "beside": 0}
    for _round in range(160):
        tables = _generated(dice)
        document = _document(_contract(*(table["expose"] for table in tables)))
        reached: Dict[str, set] = {who: set() for who in (HOME, OTHER, FREE, THIRD)}
        for one in document:
            for arn in one["Resource"]:
                pattern = arn.split(":::", 1)[1].split("/", 1)[1]
                reached[one["Principal"]["AWS"]] |= {k for k in keys if fnmatchcase(k, pattern)}
        said = [(table["place"], table["whole"], table["less"]) for table in tables]
        for who in (OTHER, FREE, THIRD):
            shut = {k for k in keys for t in tables if who in t["less"] and _holds(t["place"], k)}
            granted = {
                k for k in keys for t in tables if who in t["whole"] and _holds(t["place"], k)
            }
            assert reached[who] <= granted, (who, said)
            assert not reached[who] & shut, (who, said)
            seen["statement"] += bool(reached[who])
            seen["kept out"] += bool(granted & shut)
            for table in (t for t in tables if who in t["whole"]):
                files = {k for k in keys if _holds(table["place"], k)}
                mine = [t for t in tables if who in t["less"]]
                if not any(_holds(t["place"], k) for t in mine for k in files):
                    assert files <= reached[who], (who, table["place"], said)
                    seen["beside"] += bool(mine)
        for table in tables:
            found = _verified_as(table["expose"], document)
            assert (found or {"status": "pass"})["status"] == "pass", (found, said)
            for who in table["less"]:
                place = table["place"]
                wrong = {**_allow(who), "Resource": _at(f"{place}*")}
                assert _verified_as(table["expose"], [*document, wrong])["status"] == "fail"
    assert min(seen.values()) > 40, seen


# ── the data-loss gate ───────────────────────────────────────────────────

POLICY = "aws_s3_bucket_policy.library_loans_lf_bucket_policy_library_lake[0]"


def _allow(principal: str = OTHER) -> Dict[str, Any]:
    return {
        "Sid": "FluidLfBucketGet0",
        "Effect": "Allow",
        "Principal": {"AWS": principal},
        "Action": "s3:GetObject",
        "Resource": LOANS,
    }


TLS = {
    "Sid": "TlsOnly",
    "Effect": "Deny",
    "Principal": "*",
    "Action": "s3:*",
    "Resource": [f"arn:aws:s3:::{BUCKET}", f"arn:aws:s3:::{BUCKET}/*"],
    "Condition": {"Bool": {"aws:SecureTransport": "false"}},
}


def _plan(before: Any, after: Any, actions: Sequence[str]) -> Dict[str, Any]:
    def body(statements: Any) -> Any:
        if statements is None:
            return None
        text = statements if isinstance(statements, str) else json.dumps({"Statement": statements})
        return {"bucket": BUCKET, "policy": text}

    change = {"actions": list(actions), "before": body(before), "after": body(after)}
    return {
        "resource_changes": [
            {
                "address": POLICY,
                "mode": "managed",
                "type": "aws_s3_bucket_policy",
                "change": change,
            }
        ]
    }


def _counted(plan: Any) -> int:
    """The removals the gate counts of a plan that destroys the one bucket policy."""
    eng = SimpleNamespace(plugin=get_iac_plugin("aws"), workdir="x", env={})
    removals, summary = [(POLICY, "aws_s3_bucket_policy")], {"add": 0, "change": 0, "remove": 1}
    access, _shown = engine._removed_access(eng, summary, removals, plan)
    return engine._data_bearing_changes(summary, removals, eng.plugin, access)[0]["remove"]


def test_taking_readers_out_is_no_data_loss():
    listing = {**_allow(), "Action": ["s3:ListBucket", "s3:GetBucketLocation"]}
    assert _counted(_plan([_allow(), listing], None, ["delete"])) == 0


@pytest.mark.parametrize(
    "before",
    [
        [_allow(), TLS],
        [TLS],
        [{**_allow(), "Action": ["s3:GetObject", "s3:PutObject"]}],
        [{**_allow(), "Action": "s3:*"}],
        [{k: v for k, v in _allow().items() if k != "Principal"} | {"NotPrincipal": "*"}],
        [],
        "not json",
        None,
    ],
    ids=["a Deny beside", "a Deny", "writes", "everything", "NotPrincipal", "empty", "odd", "none"],
)
def test_a_policy_that_does_more_or_cannot_be_read_stays_with_the_gate(before):
    assert _counted(_plan(before, None, ["delete"])) == 1
    assert removed_reader_policies(_plan(before, None, ["delete"])) == []


def test_an_unread_plan_stays_with_the_gate():
    assert _counted(None) == 1


def test_events_that_do_not_account_for_every_removal_excuse_none():
    eng = SimpleNamespace(plugin=get_iac_plugin("aws"), workdir="x", env={})
    plan = _plan([_allow()], None, ["delete"])
    found = engine._removed_access(eng, {"remove": 2}, [(POLICY, "aws_s3_bucket_policy")], plan)
    assert found == ([], plan)


def test_a_plan_that_only_destroys_names_the_deny_it_loses(monkeypatch):
    """Through the review itself, which reads the plan of an apply that changes nothing else."""
    said: List[str] = []

    class _Stop(Exception):
        pass

    def gates(*args: Any, **_kw: Any) -> None:
        said.extend(args[5])
        raise _Stop

    monkeypatch.setattr(engine, "_enforce_gates", gates)
    for name in ("_report_plan_notices", "_report_removal_notices", "_report_suppressed_drift"):
        monkeypatch.setattr(engine, name, lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "_stop_for_refused_removals", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "_shown_for_review", lambda _eng, _changes, shown: shown)
    monkeypatch.setattr(engine, "_report_refreshed_notices", lambda *_a, **_k: None)
    monkeypatch.setattr(engine._state_owner, "review_removals", lambda *_a, **_k: None)
    monkeypatch.setattr(engine._table_hold, "review", lambda *_a, **_k: [])
    monkeypatch.setattr(engine.policy_removal, "policy_removals", lambda *_a, **_k: [])
    eng = SimpleNamespace(
        plugin=get_iac_plugin("aws"),
        workdir="x",
        env={},
        contract={},
        module={},
        target=None,
        provider="aws",
    )
    removals = [(POLICY, "aws_s3_bucket_policy")]
    changes = {"add": 0, "change": 0, "remove": 1}
    with pytest.raises(_Stop):
        engine._review_plan(
            eng, None, None, changes, removals, shown=_plan([_allow(), TLS], None, ["delete"])
        )
    (line,) = said
    assert "TlsOnly" in line and "state rm" in line and "FluidLfBucketGet" in line


def test_the_review_of_a_plan_asks_for_both(monkeypatch):
    """The gate itself, with what it hands on."""
    asked: Dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def counted(changes: Any, removals: Any, plugin: Any = None, access: Any = ()) -> Any:
        asked["access"] = list(access)
        raise _Stop

    monkeypatch.setattr(engine, "_data_bearing_changes", counted)
    eng = SimpleNamespace(plugin=get_iac_plugin("aws"), workdir="x", env={})
    with pytest.raises(_Stop):
        engine._review_plan(
            eng,
            None,
            None,
            {"add": 0, "change": 0, "remove": 1},
            [(POLICY, "aws_s3_bucket_policy")],
            shown=_plan([_allow()], None, ["delete"]),
        )
    assert asked["access"] == [POLICY]


def test_a_rewrite_that_loses_a_deny_is_a_line_for_the_gate():
    (line,) = lost_denies(_plan([_allow(), TLS], [_allow(FREE)], ["update"]))
    assert "TlsOnly" in line and f"tofu state rm '{POLICY}'" in line
    assert line.index("state rm") < line.index("bucketPolicy: none")
    (gone,) = lost_denies(_plan([_allow(), TLS], None, ["delete"]))
    assert "TlsOnly" in gone
    assert line in get_iac_plugin("aws").plan_data_changes(
        _plan([_allow(), TLS], [_allow(FREE)], ["update"])
    )
    assert lost_denies(_plan([_allow(), TLS], None, ["update"])), "the new one is not known yet"
    same = {**TLS, "Sid": "renamed", "Resource": list(reversed(TLS["Resource"]))}
    assert lost_denies(_plan([_allow(), TLS], [_allow(FREE), same], ["update"])) == []
    assert lost_denies(_plan([_allow()], [_allow(FREE)], ["update"])) == []
    assert lost_denies(_plan([TLS], [TLS], ["no-op"])) == []


# ── fluid verify ─────────────────────────────────────────────────────────


class _Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


HOME_ACCOUNT = "arn:aws:iam::123456789012:root"


def _verified(
    live: Any,
    authz: Optional[Dict[str, Any]] = DENY,
    grants: Sequence[Any] = (HOME, OTHER),
    owner: Any = "123456789012",
) -> Any:
    return _verified_as(_expose(grants, authz), live, owner)


def _verified_as(expose: Dict[str, Any], live: Any, owner: Any = "123456789012") -> Any:
    def get_bucket_policy(Bucket: str, ExpectedBucketOwner: Any = None) -> Dict[str, Any]:
        assert Bucket == BUCKET
        if isinstance(live, Exception):
            raise live
        if ExpectedBucketOwner is not None:  # S3 refuses the call for another one than the owner
            assert len(ExpectedBucketOwner) == 12 and ExpectedBucketOwner.isdigit()
            if isinstance(owner, Exception):
                raise owner
            if ExpectedBucketOwner != owner:
                raise _Refused("AccessDenied")
        return {"Policy": live if isinstance(live, str) else json.dumps({"Statement": live})}

    client = SimpleNamespace(get_bucket_policy=get_bucket_policy)
    return restricted_files_dimension(
        expose["exposeId"],
        expose,
        expose["binding"],
        region="eu-west-1",
        factory=lambda *_a: client,
    )


@pytest.mark.parametrize("authz", [DENY, ROWS], ids=["deny", "rows"])
def test_verify_fails_where_the_live_policy_lets_a_restricted_reader_in(authz):
    """As an earlier forge wrote it."""
    found = _verified([_allow()], authz)
    assert found["status"] == "fail"
    assert OTHER in found["message"] and f"s3://{BUCKET}/loans/" in found["message"]


@pytest.mark.parametrize(
    "statement",
    [
        {"Principal": {"AWS": "222222222222"}},
        {"Principal": {"AWS": [FREE, OTHER_ACCOUNT]}},
        {"Principal": "*"},
        {"Action": ["s3:Get*"]},
        {"Resource": f"arn:aws:s3:::{BUCKET}/*"},
        {"Resource": f"arn:aws:s3:::{BUCKET}/loans/2026/*"},
        {"Action": "s3:GetObjectVersion"},
    ],
)
def test_verify_sees_wider_statements(statement):
    assert _verified([{**_allow(), **statement}])["status"] == "fail"


HOME_DENY = {"columnRestrictions": [{"principal": HOME, "columns": ["email"], "access": "deny"}]}
HOME_ROWS = {"rowFilters": [{"principal": HOME, "name": "eu_only", "where": "region = 'EU'"}]}


@pytest.mark.parametrize("authz", [HOME_DENY, HOME_ROWS], ids=["deny", "rows"])
@pytest.mark.parametrize("account", [HOME_ACCOUNT, "123456789012"])
def test_verify_leaves_the_owners_whole_account_to_its_iam_policies(authz, account):
    """A statement for a whole account hands the right to that account, whose administrators give
    it on ("Because the policy grants trust only to the account":
    https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies.html#policies-syntax-examples).
    In the account of the bucket an IAM policy alone is enough as well
    (https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_evaluation-logic.html), so
    the statement decides nothing there."""
    found = _verified([{**_allow(account), "Action": "s3:*"}], authz, [HOME, FREE])
    assert found["status"] == "warn"
    assert HOME in found["message"] and "its own IAM policies" in found["message"]
    assert "were not looked at" in found["message"]


@pytest.mark.parametrize("who", [HOME, "*"], ids=["the reader itself", "anyone"])
def test_verify_fails_a_statement_that_opens_the_files_in_the_owners_account(who):
    both = [_allow(HOME_ACCOUNT), _allow(who)]
    for live in (both, both[::-1]):
        found = _verified(live, HOME_DENY, [HOME, FREE])
        assert found["status"] == "fail" and "IAM policies" not in found["message"]


def test_verify_fails_a_statement_for_the_whole_of_another_account():
    found = _verified([_allow(OTHER_ACCOUNT)])
    assert found["status"] == "fail" and f"lets {OTHER_ACCOUNT} read" in found["message"]


def test_verify_fails_a_statement_for_the_owners_account_that_is_restricted_itself():
    whole = {"principal": HOME_ACCOUNT, "columns": ["email"], "access": "deny"}
    found = _verified([_allow(HOME_ACCOUNT)], {"columnRestrictions": [whole]}, [FREE])
    assert found["status"] == "fail"


@pytest.mark.parametrize("account, reader", [(HOME_ACCOUNT, HOME), (OTHER_ACCOUNT, OTHER)])
def test_verify_does_not_judge_a_whole_account_without_the_owner(account, reader):
    authz = {"columnRestrictions": [{"principal": reader, "columns": ["email"], "access": "deny"}]}
    found = _verified([_allow(account)], authz, [reader, FREE], owner=_Refused("SlowDown"))
    assert found["status"] == "warn"
    assert "whether that account owns the bucket could not be told" in found["message"]


@pytest.mark.parametrize(
    "live",
    [
        [],
        [_allow(FREE)],
        [{**_allow(), "Action": "s3:ListBucket"}],
        [{**_allow(), "Resource": f"arn:aws:s3:::{BUCKET}/fines/*"}],
        [TLS],
        _Refused("NoSuchBucketPolicy"),
    ],
    ids=["empty", "another reader", "listing", "another prefix", "a Deny only", "no policy"],
)
def test_verify_passes_a_policy_that_lets_none_of_them_in(live):
    assert _verified(live)["status"] == "pass"


@pytest.mark.parametrize(
    "live",
    [
        _Refused("AccessDenied"),
        "not json",
        [{**_allow(), "Condition": {"StringEquals": {"aws:PrincipalOrgID": "o-1"}}}],
        [_allow(), {**_allow(), "Effect": "Deny", "Condition": {"Null": {"aws:x": "true"}}}],
        [_allow(), {**_allow(), "Effect": "Deny"}],
    ],
    ids=["no right to read it", "odd", "a condition", "a Deny with one", "a Deny beside it"],
)
def test_verify_does_not_pass_what_it_cannot_judge(live):
    found = _verified(live)
    assert found["status"] == "warn" and "could not be judged" in found["message"]


def test_verify_fails_an_open_bucket_beside_an_allow_list():
    """Every grantee is on the list, so nobody is restricted by name."""
    public = {**_allow(), "Principal": "*"}
    assert _verified([public], ALLOW, [FREE])["status"] == "fail"
    some = {**public, "Condition": {"StringEquals": {"aws:PrincipalOrgID": "o-1"}}}
    assert _verified([some], ALLOW, [FREE])["status"] == "warn"
    outside = {**some, "Effect": "Deny", "Condition": {"StringNotEquals": {"aws:SourceVpce": "v"}}}
    assert _verified([public, outside], ALLOW, [FREE])["status"] == "warn"


def test_verify_is_not_put_off_by_a_deny_for_somebody_else():
    """A canonical user, or the id of a deleted role."""
    gone = {**_allow(), "Effect": "Deny", "Principal": {"AWS": "AROAEXAMPLEID"}}
    assert _verified([_allow(), gone])["status"] == "fail"


@pytest.mark.parametrize("who", [{"AWS": "AROAEXAMPLEID"}, {"CanonicalUser": "79a59df900b949e5"}])
def test_verify_does_not_guess_who_an_id_is(who):
    found = _verified([{**_allow(), "Principal": who}])
    assert found["status"] == "warn" and "could not be judged who that is" in found["message"]


def test_verify_does_not_pass_a_policy_that_validate_refuses():
    found = _verified([], ROWS, [FREE])  # a filter for a reader without a grant
    assert found["status"] == "warn" and "fluid validate refuses" in found["message"]


def test_verify_is_not_put_off_by_a_deny_that_stops_no_reader():
    """The usual one, for requests without TLS, and one on other objects."""
    assert _verified([_allow(), TLS])["status"] == "fail"
    fines = {**_allow(), "Effect": "Deny", "Resource": f"arn:aws:s3:::{BUCKET}/fines/*"}
    assert _verified([_allow(), fines])["status"] == "fail"


def test_verify_judges_a_denied_account_and_an_allow_list():
    assert _verified([_allow()], WHOLE, [FREE])["status"] == "fail"
    assert _verified([_allow(FREE)], WHOLE, [FREE])["status"] == "pass"
    found = _verified([_allow("arn:aws:iam::444444444444:role/copy")], ALLOW, [FREE])
    assert found["status"] == "warn" and "does not name it" in found["message"]


@pytest.mark.parametrize("authz", [DENY, ROWS, WHOLE], ids=["deny", "rows", "an account"])
def test_verify_finds_nothing_in_what_forge_writes(authz):
    """The two sides share one rule: whoever gets a statement passes."""
    grants = [FREE, OTHER] if authz is ROWS else [FREE]
    other = _expose([OTHER], table="open_loans", path="")
    written = {line.split(" ")[0] for line in _statements(_contract(_expose(grants, authz), other))}
    assert written == {FREE}
    assert _verified([_allow(one) for one in written], authz, grants)["status"] == "pass"


def test_the_check_reaches_the_report(capsys):
    from fluid_build.cli._verify_storage_policy import storage_policy
    from fluid_build.cli.verify import _render_restriction_notes

    expose = _expose([HOME, OTHER], ROWS)
    client = SimpleNamespace(
        get_bucket_policy=lambda Bucket: {"Policy": json.dumps({"Statement": [_allow()]})}
    )
    found = storage_policy(
        "loans",
        expose,
        expose["binding"],
        contract=_contract(expose),
        region="eu-west-1",
        factory=lambda *_a: client,
    )
    assert found.dimensions["restrictedFiles"]["status"] == "fail"
    _render_restriction_notes({"status": "warn", "message": "m"}, "Files of restricted readers")
    assert "Files of restricted readers (Lake Formation)" in capsys.readouterr().out


def test_verify_is_quiet_where_nobody_is_restricted():
    assert _verified([_allow()], None) is None


# ── a location that is not registered ────────────────────────────────────


def _said(*exposes: Dict[str, Any]) -> Any:
    """``(warnings, notes)`` on the registration of a location."""
    contract = _contract(*exposes)
    errors, warnings = validate_governance(contract)
    assert errors == []
    return (
        [one for one in warnings if "Lake Formation" in one and "register" in one],
        [one for one in governance_notes(contract) if "registerLocation" in one],
    )


def _registering(grants: Sequence[Any], authz: Any, register: Any, **where: Any) -> Dict[str, Any]:
    expose = _expose(grants, authz, **where)
    lake = expose["binding"]["governance"]["lakeFormation"]
    lake.pop("registerLocation") if register is None else lake.update(registerLocation=register)
    return expose


@pytest.mark.parametrize("authz", [DENY, ROWS], ids=["deny", "rows"])
def test_a_restriction_on_an_unregistered_location_is_a_warning(authz):
    (line,), notes = _said(_registering([HOME, OTHER], authz, None))
    assert notes == [] and OTHER in line and HOME not in line
    assert f"s3://{BUCKET}/loans/" in line
    assert "true if this product is to register" in line
    assert "false if somebody else has registered it" in line
    assert "destroy of this product takes the registration away" in line


def test_false_written_out_leaves_it_to_somebody_else_and_is_a_note():
    """``fluid validate --strict`` fails on a warning, and not on a note."""
    warnings, (line,) = _said(_registering([HOME, OTHER], DENY, False))
    assert warnings == [] and OTHER in line and "forge did not check" in line
    assert "take them away from the readers" in line


def test_the_place_in_the_warning_is_the_tables():
    (line,), _notes = _said(_registering([OTHER], DENY, None, path=None))
    assert f"s3://{BUCKET}/library/loans/" in line


def test_nothing_is_registered_without_a_bucket():
    def said(authz: Any, register: Any) -> Any:
        expose = _registering([HOME, OTHER], authz, register)
        del expose["binding"]["location"]["bucket"]
        assert "aws_lakeformation_resource" not in get_iac_plugin("aws").emit(_contract(expose))
        return _said(expose)

    (line,), _ = said(DENY, True)
    assert "registers nothing" in line and OTHER in line and "not protected" in line
    (line,), _ = said(None, True)
    assert "registers nothing" in line and "not protected" not in line
    (line,), _ = said(DENY, None)
    assert "without it nothing is registered" in line
    assert said(None, None) == ([], [])


def test_an_expose_that_registers_nothing_covers_nothing():
    """Without a database the emitter registers no location."""
    above = _expose([FREE], table="lake", path="")
    del above["binding"]["location"]["database"]
    assert "aws_lakeformation_resource" not in get_iac_plugin("aws").emit(_contract(above))
    (line,), _notes = _said(_registering([OTHER], DENY, None), above)
    assert "does not register" in line


def test_a_list_of_columns_by_hand_is_a_restriction_too():
    part = {"principal": OTHER, "permissions": ["SELECT"], "columns": ["id"]}
    (line,), _notes = _said(_registering([part], None, None))
    assert OTHER in line


@pytest.mark.parametrize("register", [None, False])
def test_nothing_is_said_where_it_is_registered_or_nobody_is_restricted(register):
    assert _said(_expose([HOME, OTHER], DENY)) == ([], [])
    assert _said(_registering([HOME, OTHER], None, register)) == ([], [])
    describe = {"principal": OTHER, "permissions": ["DESCRIBE"]}
    assert _said(_registering([HOME, describe], None, register)) == ([], [])


@pytest.mark.parametrize(
    "path, bucket, covered",
    [
        ("", BUCKET, True),
        (None, BUCKET, True),  # without a path the whole bucket is registered
        ("loans/", BUCKET, True),
        ("loans", BUCKET, True),
        ("loan", BUCKET, False),
        ("fines/", BUCKET, False),
        ("", "x", False),
    ],
)
@pytest.mark.parametrize("register", [None, False])
def test_a_location_that_another_expose_registers_is_covered(path, bucket, covered, register):
    above = _expose([FREE], table="lake", path=path)
    above["binding"]["location"]["bucket"] = bucket
    found = _said(_registering([OTHER], DENY, register), above)
    assert (found == ([], [])) is covered
