# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A reference rule runs on the local provider: a value must exist in another product's column.

A ``valid_values`` column that declares ``labels.references: <product id>.<column>`` is
checked against that product's file, found through the workspace's contracts as an
embedded-SQL build finds a ``consumes[]`` upstream. The local provider used to pass no
resolver, so the rule always read "not executed: this platform cannot look up another
product's table", in dev and CI where it is cheapest to catch. Every case the file cannot
be read in stays "not executed" and says why: never passed, never read outside the
directories a contract may declare files in.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.providers.local_validation import LocalValidationProvider
from fluid_build.providers.quality_engine import rule_references
from fluid_build.util.column_reference import ReferenceScope

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

UPSTREAM_ID = "example.branches_v1"
#: The loans product lists both upstreams its rules read in consumes[].
SCOPE = ReferenceScope("example.loans_v1", consumed=(UPSTREAM_ID, "example.members_v1"))
RULE = {"id": "branch_ref", "type": "valid_values", "selector": "branch_id", "severity": "error"}


def _write_parquet(path: Path, ids: List[Optional[int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = " UNION ALL ".join(
        f"SELECT {'NULL' if i is None else i}::INTEGER AS branch_id" for i in ids
    )
    con = duckdb.connect()
    written = path.with_name("written.tmp")  # DuckDB is not asked to write a name with ``*``
    quoted = str(written).replace("'", "''")
    con.execute(f"COPY ({rows}) TO '{quoted}' (FORMAT PARQUET)")
    con.close()
    written.replace(path)


def _upstream_contract(
    exposes: Optional[List[Dict[str, Any]]] = None,
    product_id: str = UPSTREAM_ID,
) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": product_id,
        "name": "Library branches",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "exposes": exposes or [_expose("branches", "data/branches.parquet")],
    }


def _expose(
    expose_id: str,
    path: Optional[str],
    *,
    fmt: str = "parquet",
    platform: str = "local",
    columns: tuple = ("branch_id",),
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"path": path} if path else {}
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": platform, "format": fmt, "location": location},
        "contract": {"schema": [{"name": c, "type": "integer"} for c in columns]},
    }


class Workspace:
    """A workspace holding an upstream product and the downstream directory that checks it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "fluid.workspace.yaml").write_text("{}\n", encoding="utf-8")
        self.upstream_dir = root / "branches"
        self.downstream_dir = root / "loans"
        self.downstream_dir.mkdir()

    def upstream(self, contract: Optional[Dict[str, Any]] = None, *, at: str = "branches") -> Path:
        directory = self.root / at
        directory.mkdir(parents=True, exist_ok=True)
        text = yaml.safe_dump(contract or _upstream_contract())
        (directory / "contract.fluid.yaml").write_text(text, encoding="utf-8")
        return directory

    def loans(self, ids: List[Optional[int]]) -> None:
        _write_parquet(self.downstream_dir / self.own, ids)

    #: The file of the downstream product, in its own directory.
    own: str = "loans.parquet"

    #: The products the checked rules may read, and the downstream column's label.
    scope: Optional[ReferenceScope] = SCOPE
    label: str = f"{UPSTREAM_ID}.branch_id"

    def check(self, rules: Optional[List[Dict[str, Any]]] = None, *, env: Optional[str] = None):
        spec = {
            "exposeId": "loans",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": self.own},
            },
            "contract": {
                "schema": [
                    {"name": "loan_id", "type": "integer"},
                    {"name": "branch_id", "type": "integer", "labels": {"references": self.label}},
                ]
            },
        }
        config: Dict[str, Any] = {
            "base_dir": str(self.downstream_dir),
            "reference_scope": self.scope,
        }
        if env:
            config["env"] = env
        return LocalValidationProvider(config).run_quality_checks(spec, rules or [dict(RULE)])


@pytest.fixture()
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    for name in ("FLUID_UPSTREAM_CONTRACTS", "FLUID_DUCKDB_ALLOWED_DIRS", "FLUID_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    return Workspace(tmp_path.resolve())


def _not_executed(issues: List[Any]) -> str:
    assert len(issues) == 1, [i.message for i in issues]
    assert issues[0].actual == "not executed", issues[0].message
    return issues[0].message


# ── the rule runs ──────────────────────────────────────────────────────────


def test_a_dangling_id_fails_and_passes_once_it_is_added(ws: Workspace) -> None:
    ws.upstream()
    _write_parquet(ws.root / "branches" / "data" / "branches.parquet", [1, 2])
    ws.loans([1, 2, 9])
    (issue,) = ws.check()
    assert issue.actual == "1 value(s) missing"
    assert f"{UPSTREAM_ID}.branch_id" in issue.message

    _write_parquet(ws.root / "branches" / "data" / "branches.parquet", [1, 2, 9])
    assert ws.check() == []


# ── a rule reads only the products in its contract's scope ─────────────────


def _filled(ws: Workspace, loans: List[Optional[int]]) -> None:
    """The branches 1 and 2 upstream, and ``loans`` downstream."""
    ws.upstream()
    _write_parquet(ws.root / "branches" / "data" / "branches.parquet", [1, 2])
    ws.loans(loans)


def test_a_product_the_contract_does_not_consume_is_not_looked_up(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners import _reference_files

    def _never(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("an out-of-scope head was looked up in the workspace")

    _filled(ws, [1, 2, 9])
    monkeypatch.setattr(_reference_files, "resolve_reference_file", _never)
    ws.scope = ReferenceScope("example.loans_v1")
    message = _not_executed(ws.check())
    assert message == (
        f"Rule 'branch_ref' checks 'branch_id' against {UPSTREAM_ID}.branch_id, but "
        f"{UPSTREAM_ID} is not this product and consumes[] does not list it (list it in "
        "consumes[], or, as the operator, in FLUID_QUALITY_REFERENCE_ALLOWLIST), so nothing "
        "was checked"
    )


def test_a_head_the_workspace_reads_as_another_product_is_refused(ws: Workspace) -> None:
    # ``example`` is in scope and the head starts with it, but the workspace reads the head as
    # the product ``example.branches_v1``, which is not.
    _filled(ws, [1, 2, 9])
    ws.scope = ReferenceScope("example.loans_v1", ("example",))
    message = _not_executed(ws.check())
    assert f"{UPSTREAM_ID} is not this product and consumes[] does not list it" in message


def test_a_consumed_product_is_read(ws: Workspace) -> None:
    _filled(ws, [1, 2, 9])
    contract = {
        "id": "example.loans_v1",
        "consumes": [{"productId": UPSTREAM_ID, "exposeId": "branches"}],
    }
    ws.scope = ReferenceScope.of(contract, {})
    (issue,) = ws.check()
    assert issue.actual == "1 value(s) missing"


def test_the_operators_allow_list_adds_a_product(ws: Workspace) -> None:
    _filled(ws, [1, 2, 9])
    environ = {"FLUID_QUALITY_REFERENCE_ALLOWLIST": f" example.members_v1 , {UPSTREAM_ID} "}
    ws.scope = ReferenceScope.of({"id": "example.loans_v1"}, environ)
    (issue,) = ws.check()
    assert issue.actual == "1 value(s) missing"


def test_without_a_scope_no_other_product_is_read(ws: Workspace) -> None:
    _filled(ws, [1, 2, 9])
    ws.scope = None
    message = _not_executed(ws.check())
    assert "this check was given no contract to scope its references to" in message


def test_a_null_child_is_not_a_missing_reference(ws: Workspace) -> None:
    _filled(ws, [1, None, 2, None])
    assert ws.check() == []


def test_the_csv_and_json_readers(ws: Workspace) -> None:
    ws.loans([1, 7])
    csv = ws.root / "branches" / "data" / "branches.csv"
    csv.parent.mkdir(parents=True)
    csv.write_text("branch_id\n1\n2\n", encoding="utf-8")
    ws.upstream(_upstream_contract([_expose("branches", "data/branches.csv", fmt="csv")]))
    assert "1 value(s) missing" in ws.check()[0].actual

    jsonl = ws.root / "branches" / "data" / "branches.json"
    jsonl.write_text('{"branch_id": 1}\n{"branch_id": 7}\n', encoding="utf-8")
    ws.upstream(_upstream_contract([_expose("branches", "data/branches.json", fmt="json")]))
    assert ws.check() == []


def test_a_directory_binding_reads_every_file_in_it(ws: Workspace) -> None:
    ws.loans([1, 2])
    _write_parquet(ws.root / "branches" / "data" / "part-1.parquet", [1])
    _write_parquet(ws.root / "branches" / "data" / "part-2.parquet", [2])
    ws.upstream(_upstream_contract([_expose("branches", "data/")]))
    assert ws.check() == []


def test_a_path_holding_a_quote_is_read_as_one_literal(ws: Workspace) -> None:
    ws.loans([1])
    _write_parquet(ws.root / "branches" / "data" / "o'brien's.parquet", [1])
    ws.upstream(_upstream_contract([_expose("branches", "data/o'brien's.parquet")]))
    assert ws.check() == []


_NAMES = pytest.mark.skipif(os.name == "nt", reason="Windows allows no * or ? in a name")
_LINKS = pytest.mark.skipif(os.name == "nt", reason="a link needs a right most accounts lack")


@pytest.mark.parametrize(
    "name, other",
    [
        pytest.param("b[1]", "b1", id="set"),
        pytest.param("b*", "bb", id="star", marks=_NAMES),
        pytest.param("b?", "bc", id="one", marks=_NAMES),
    ],
)
def test_the_declared_file_is_read_and_not_one_its_name_matches(
    ws: Workspace, name: str, other: str
) -> None:
    ws.loans([1])
    data = ws.root / "branches" / "data"
    ws.upstream(_upstream_contract([_expose("branches", f"data/{name}.parquet")]))
    _write_parquet(data / f"{name}.parquet", [1])
    _write_parquet(data / f"{other}.parquet", [2])
    assert ws.check() == []

    _write_parquet(data / f"{name}.parquet", [2])
    _write_parquet(data / f"{other}.parquet", [1])
    (issue,) = ws.check()
    assert issue.actual == "1 value(s) missing"


def test_the_checked_file_is_read_and_not_the_one_it_refers_to(ws: Workspace) -> None:
    ws.own = "v[1].parquet"
    ws.loans([1])
    upstream = _upstream_contract([_expose("branches", "../loans/v1.parquet")])
    ws.upstream(upstream)
    _write_parquet(ws.downstream_dir / "v1.parquet", [2])
    (issue,) = ws.check()
    assert issue.actual == "1 value(s) missing"


@_LINKS
@pytest.mark.parametrize(
    "path, link",
    [
        ("data/b[1].parquet", "data/b[[]1].parquet"),
        ("data [1]/b.parquet", "data [[]1]"),
        ("data [1]/", "data [[]1]"),
        ("data/B[1].parquet", "data/B[[]1].parquet"),
    ],
    ids=["file", "folder of the file", "folder", "other letter case"],
)
def test_a_link_at_an_escaped_name_is_not_read(
    ws: Workspace, tmp_path_factory: pytest.TempPathFactory, path: str, link: str
) -> None:
    """The id 7 is only in a file outside the workspace: a check that reads it would pass."""
    ws.loans([7])
    outside = tmp_path_factory.mktemp("outside")
    _write_parquet(outside / "b.parquet", [7])
    home = ws.root / "branches"
    ws.upstream(_upstream_contract([_expose("branches", path)]))
    _write_parquet(home / (path + "b.parquet" if path.endswith("/") else path.lower()), [1])
    (home / link).symlink_to(outside / "b.parquet" if link.endswith(".parquet") else outside)
    (issue,) = ws.check()
    assert issue.actual in ("1 value(s) missing", "not executed")


@_NAMES
def test_a_backslash_in_a_name_is_not_a_folder(ws: Workspace) -> None:
    ws.own = "b\\c[1].parquet"
    ws.loans([7])
    _write_parquet(ws.downstream_dir / "b" / "c[1].parquet", [1])
    ws.upstream(_upstream_contract([_expose("branches", "../loans/b/c[1].parquet")]))
    (issue,) = ws.check()
    assert issue.severity == "error" and "write the path with '/', not a backslash" in issue.message


@_LINKS
def test_a_link_out_of_the_workspace_leaves_only_its_own_rule_out(
    ws: Workspace, tmp_path_factory: pytest.TempPathFactory
) -> None:
    ws.loans([1])
    outside = tmp_path_factory.mktemp("outside") / "b.parquet"
    _write_parquet(outside, [1])
    ws.upstream(_upstream_contract([_expose("branches", "data/b[1].parquet")]))
    (ws.root / "branches" / "data").mkdir()
    (ws.root / "branches" / "data" / "b[1].parquet").symlink_to(outside)
    (issue,) = ws.check(
        [dict(RULE), {"id": "ids", "type": "completeness", "selector": "branch_id"}]
    )
    assert issue.actual == "not executed"


@_NAMES
def test_a_directory_with_a_file_named_like_its_pattern_is_read_whole(ws: Workspace) -> None:
    ws.loans([1, 2, 3])
    for name, ids in (("part-1", [1]), ("part-2", [2]), ("*", [3])):
        _write_parquet(ws.root / "branches" / "data" / f"{name}.parquet", ids)
    ws.upstream(_upstream_contract([_expose("branches", "data/")]))
    assert ws.check() == []


@_NAMES
def test_a_backslash_in_the_name_of_a_directory_is_not_a_folder(ws: Workspace) -> None:
    ws.loans([7])
    home = ws.root / "branches"
    for folder, ids in (("a[1]\\z", [1]), ("a1\\z", [7]), ("a1/z", [7])):
        _write_parquet(home / folder / "b.parquet", ids)
    ws.upstream(_upstream_contract([_expose("branches", "a[1]\\z/")]))
    assert "write the path with '/', not a backslash" in _not_executed(ws.check())


def test_the_columns_of_key_value_folders_stay(ws: Workspace) -> None:
    ws.own = "year=2024/v[1].parquet"
    ws.loans([1])
    spec = {
        "exposeId": "loans",
        "binding": {"platform": "local", "format": "parquet", "location": {"path": ws.own}},
        "contract": {"schema": [{"name": "year", "type": "integer"}]},
    }
    rule = {"id": "years", "type": "completeness", "selector": "year", "severity": "error"}
    provider = LocalValidationProvider({"base_dir": str(ws.downstream_dir)})
    assert provider.run_quality_checks(spec, [rule]) == []


@pytest.mark.parametrize("folder", ["branch_id=1/old [1]", "old [1]/branch_id=1"])
def test_the_columns_of_key_value_folders_stay_for_a_directory(ws: Workspace, folder: str) -> None:
    ws.loans([1])
    path = ws.root / "branches" / folder / "part-1.parquet"
    path.parent.mkdir(parents=True)
    con = duckdb.connect()
    con.execute(f"COPY (SELECT 5 AS other) TO '{path.with_name('part.tmp')}' (FORMAT PARQUET)")
    con.close()
    path.with_name("part.tmp").replace(path)
    ws.upstream(_upstream_contract([_expose("branches", f"{folder}/")]))
    assert ws.check() == []


def test_a_directory_whose_name_holds_a_pattern_is_read_whole(ws: Workspace) -> None:
    ws.loans([1, 2])
    for part, ids in (("part-1", [1]), ("part-2", [2])):
        _write_parquet(ws.root / "branches" / "old [1]" / f"{part}.parquet", ids)
    ws.upstream(_upstream_contract([_expose("branches", "old [1]/")]))
    assert ws.check() == []

    # A directory that the name matches as a pattern is another one, and is not read.
    ws.loans([1, 2, 3])
    _write_parquet(ws.root / "branches" / "old 1" / "part-3.parquet", [3])
    (issue,) = ws.check()
    assert issue.actual == "1 value(s) missing"


def test_an_env_variable_in_the_upstream_path_is_rendered(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws.loans([1])
    _write_parquet(ws.root / "branches" / "shared" / "branches.parquet", [1])
    ws.upstream(
        _upstream_contract([_expose("branches", "{{ env.FLUID_DATA_DIR }}/branches.parquet")])
    )
    monkeypatch.setenv("FLUID_DATA_DIR", str(ws.root / "branches" / "shared"))
    assert ws.check() == []


def test_a_rule_over_several_columns_resolves_each_reference(ws: Workspace) -> None:
    ws.upstream()
    _write_parquet(ws.root / "branches" / "data" / "branches.parquet", [1])
    members = _upstream_contract(
        [_expose("members", "data/members.parquet", columns=("member_id",))],
        product_id="example.members_v1",
    )
    ws.upstream(members, at="members")
    (ws.root / "members" / "data").mkdir(parents=True)
    con = duckdb.connect()
    con.execute(
        f"COPY (SELECT 5 AS member_id UNION ALL SELECT 6) TO "
        f"'{ws.root / 'members' / 'data' / 'members.parquet'}' (FORMAT PARQUET)"
    )
    con.execute(
        f"COPY (SELECT 1 AS branch_id, 5 AS member_id UNION ALL SELECT 1, 7) TO "
        f"'{ws.downstream_dir / 'loans.parquet'}' (FORMAT PARQUET)"
    )
    con.close()
    spec = {
        "exposeId": "loans",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "loans.parquet"},
        },
        "contract": {
            "schema": [
                {"name": "branch_id", "labels": {"references": f"{UPSTREAM_ID}.branch_id"}},
                {"name": "member_id", "labels": {"references": "example.members_v1.member_id"}},
            ]
        },
    }
    rule = {**RULE, "selector": "branch_id,member_id"}
    provider = LocalValidationProvider(
        {"base_dir": str(ws.downstream_dir), "reference_scope": SCOPE}
    )
    (issue,) = provider.run_quality_checks(spec, [rule])
    assert "invalid values in 'member_id'" in issue.message
    assert "branch_id" not in issue.message  # every branch id is in the branch list


# ── what stays "not executed", and says why ──────────────────────────────────


def test_a_missing_upstream_file_is_not_executed_and_names_the_path(ws: Workspace) -> None:
    ws.upstream()
    ws.loans([1])
    message = _not_executed(ws.check())
    assert str(ws.root / "branches" / "data" / "branches.parquet") in message
    assert "has not been built here" in message and "so nothing was checked" in message


def test_no_workspace_and_no_upstream_root_says_where_it_looked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FLUID_UPSTREAM_CONTRACTS", raising=False)
    alone = Workspace(tmp_path.resolve())
    (alone.root / "fluid.workspace.yaml").unlink()
    alone.loans([1])
    message = _not_executed(alone.check())
    assert f"no contract in the workspace declares id '{UPSTREAM_ID}'" in message
    assert "FLUID_UPSTREAM_CONTRACTS is not set" in message


def test_two_contracts_declaring_the_product_are_named(ws: Workspace) -> None:
    ws.upstream()
    ws.upstream(at="branches_copy")
    ws.loans([1])
    message = _not_executed(ws.check())
    assert f"id '{UPSTREAM_ID}' is declared by 2 contracts" in message


def test_a_product_with_no_expose_holding_the_column_is_named(ws: Workspace) -> None:
    ws.upstream(
        _upstream_contract([_expose("branches", "data/branches.parquet", columns=("code",))])
    )
    ws.loans([1])
    message = _not_executed(ws.check())
    assert f"{UPSTREAM_ID} has no expose with a column branch_id (it exposes branches)" in message


def test_a_product_with_several_exposes_holding_the_column_is_named(ws: Workspace) -> None:
    exposes = [
        _expose("branches", "data/branches.parquet"),
        _expose("branches_archive", "data/archive.parquet"),
    ]
    ws.upstream(_upstream_contract(exposes))
    ws.loans([1])
    message = _not_executed(ws.check())
    assert "2 exposes with a column branch_id (branches, branches_archive)" in message
    assert "would be a guess" in message


@pytest.mark.parametrize(
    "expose, expected",
    [
        (
            _expose("branches", "s3://store/branches/", platform="aws"),
            "is bound to aws (s3://store/branches/*.parquet), and a local check reads files on this "
            "machine only",
        ),
        (
            _expose("branches", "data/branches.duckdb", fmt="duckdb"),
            "not a parquet, CSV or JSON file a reference check can read",
        ),
        (
            _expose("branches", None),
            "binds no location.path",
        ),
    ],
    ids=["another-platform", "duckdb-database", "no-path"],
)
def test_an_upstream_this_check_cannot_read_is_named(
    ws: Workspace, expose: Dict[str, Any], expected: str
) -> None:
    ws.upstream(_upstream_contract([expose]))
    ws.loans([1])
    assert expected in _not_executed(ws.check())


# ── the sandbox ────────────────────────────────────────────────────────────


def test_a_path_outside_the_workspace_is_never_read(ws: Workspace, tmp_path_factory) -> None:
    outside = tmp_path_factory.mktemp("elsewhere").resolve()
    _write_parquet(outside / "branches.parquet", [1])
    ws.upstream(_upstream_contract([_expose("branches", str(outside / "branches.parquet"))]))
    ws.loans([1])
    message = _not_executed(ws.check())
    assert "outside the directories it may read" in message
    assert "FLUID_DUCKDB_ALLOWED_DIRS" in message


def test_a_path_outside_the_workspace_is_refused_alike_whether_or_not_it_exists(
    ws: Workspace, tmp_path_factory
) -> None:
    """The refusal comes before any question about the file: no yes or no for a path it may not read."""
    outside = tmp_path_factory.mktemp("elsewhere").resolve()
    _write_parquet(outside / "there.parquet", [1])
    ws.loans([1])
    for name in ("there.parquet", "missing.parquet"):
        ws.upstream(_upstream_contract([_expose("branches", str(outside / name))]))
        message = _not_executed(ws.check())
        assert "outside the directories it may read" in message
        assert "does not exist" not in message and "cannot be read" not in message


@pytest.mark.parametrize(
    "location, make",
    [
        pytest.param("data/b.parquet", "unreadable_dir", id="permission-denied"),
        pytest.param(("x" * 300) + "/b.parquet", None, id="name-too-long"),
        pytest.param("data/b\x00.parquet", None, id="nul-in-the-path"),
        pytest.param("data/*\x00.parquet", None, id="nul-after-a-wildcard"),
    ],
)
def test_a_location_the_system_cannot_read_is_named_not_raised(
    ws: Workspace, location: str, make: Optional[str]
) -> None:
    """An OS error on the path is a "not executed" with its reason, never a stop of the run."""
    if os.name == "nt" or (make and os.geteuid() == 0):
        pytest.skip("needs POSIX permissions, as a user other than root")
    ws.loans([1])
    ws.upstream(_upstream_contract([_expose("branches", location)]))
    locked = ws.root / "branches" / "data"
    if make:
        locked.mkdir(parents=True)
        _write_parquet(locked / "b.parquet", [1])
        locked.chmod(0)
    try:
        message = _not_executed(ws.check())
    finally:
        if make:
            locked.chmod(0o755)
    assert "cannot be read" in message


@pytest.mark.parametrize(
    "location", ["Proj [old]/b.parquet", "data/b[1].parquet", "data/b?.parquet"]
)
def test_a_name_with_pattern_characters_is_read_as_the_file_it_is(
    ws: Workspace, location: str
) -> None:
    ws.loans([1])
    ws.upstream(_upstream_contract([_expose("branches", location)]))
    target = ws.root / "branches" / location
    target.parent.mkdir(parents=True)
    _write_parquet(target, [1])
    assert ws.check() == []


def test_an_upstream_whose_exposes_is_not_a_list_is_refused_by_name(ws: Workspace) -> None:
    ws.loans([1])
    contract = _upstream_contract([])
    contract["exposes"] = 42
    ws.upstream(contract)
    assert "has no expose with a column branch_id" in _not_executed(ws.check())


def test_a_domain_that_cannot_be_read_is_each_rules_result_not_a_stop(ws: Workspace) -> None:
    """Finding the references reads each rule's domain: an unreadable one raises nowhere."""
    ws.loans([1])
    ws.upstream()
    spec = {
        "exposeId": "loans",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "loans.parquet"},
        },
        "contract": {
            "schema": [
                {"name": "loan_id", "type": "integer"},
                {
                    "name": "branch_id",
                    "type": "integer",
                    "validationRules": 5,
                    "labels": {"references": f"{UPSTREAM_ID}.branch_id"},
                },
            ]
        },
    }
    rules = [
        dict(RULE),
        {"id": "loan_present", "type": "completeness", "selector": "loan_id", "severity": "error"},
    ]
    config = {"base_dir": str(ws.downstream_dir), "reference_scope": SCOPE}

    issues = LocalValidationProvider(config).run_quality_checks(spec, rules)

    # each rule reports for itself, the one that cannot be read and the one beside it
    assert [i.message.split(" (")[0].split(":")[0] for i in issues] == [
        "Error executing rule 'branch_ref'",
        "Rule 'loan_present' was not executed",
    ]
    # the engine's own text (it names a column) is never printed
    assert "Binder Error" not in issues[1].message and "BinderException" in issues[1].message


def test_a_symlink_leading_out_of_the_workspace_is_never_read(
    ws: Workspace, tmp_path_factory
) -> None:
    outside = tmp_path_factory.mktemp("elsewhere").resolve()
    _write_parquet(outside / "branches.parquet", [1])
    data = ws.root / "branches" / "data"
    data.mkdir(parents=True)
    (data / "branches.parquet").symlink_to(outside / "branches.parquet")
    ws.upstream()
    ws.loans([1])
    assert "outside the directories it may read" in _not_executed(ws.check())


def test_an_operator_listed_directory_can_hold_the_upstream(
    ws: Workspace, tmp_path_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path_factory.mktemp("elsewhere").resolve()
    _write_parquet(outside / "branches.parquet", [1])
    ws.upstream(_upstream_contract([_expose("branches", str(outside / "branches.parquet"))]))
    ws.loans([1])
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(outside))
    assert ws.check() == []


def _refusal_for(ws: Workspace, location: str) -> str:
    ws.upstream(_upstream_contract([_expose("branches", location)]))
    return _not_executed(ws.check())


def test_a_directory_beyond_the_roots_reads_the_same_whether_or_not_it_is_there(
    ws: Workspace, tmp_path_factory
) -> None:
    """A directory is not looked at before the path is confined, so no ``/*.parquet`` appears."""
    away = tmp_path_factory.mktemp("elsewhere").resolve()
    location = str(away / "probe")
    ws.loans([1])
    absent = _refusal_for(ws, location)
    (away / "probe").mkdir()
    present = _refusal_for(ws, location)
    assert present == absent
    assert "outside the directories it may read" in present and "*.parquet" not in present


def test_an_unreadable_parent_beyond_the_roots_is_not_told_apart(
    ws: Workspace, tmp_path_factory
) -> None:
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("needs POSIX permissions, as a user other than root")
    away = tmp_path_factory.mktemp("elsewhere").resolve()
    location = str(away / "closed" / "probe")
    ws.loans([1])
    absent = _refusal_for(ws, location)
    (away / "closed").mkdir()
    (away / "closed" / "probe").mkdir()
    (away / "closed").chmod(0)
    try:
        closed = _refusal_for(ws, location)
    finally:
        (away / "closed").chmod(0o755)
    assert closed == absent
    assert "outside the directories it may read" in closed and "cannot be read" not in closed


def test_a_symlink_beyond_the_roots_is_not_followed_into_the_message(
    ws: Workspace, tmp_path_factory
) -> None:
    """Absent, a file and a link to another file read alike: the target is not named."""
    away = tmp_path_factory.mktemp("elsewhere").resolve()
    declared = away / "alias.parquet"
    ws.loans([1])
    absent = _refusal_for(ws, str(declared))
    _write_parquet(declared, [1])
    plain = _refusal_for(ws, str(declared))
    declared.unlink()
    _write_parquet(away / "real_target_name.parquet", [1])
    declared.symlink_to(away / "real_target_name.parquet")
    linked = _refusal_for(ws, str(declared))
    assert absent == plain == linked
    assert "real_target_name" not in linked


def test_a_link_inside_the_workspace_names_no_target_either(
    ws: Workspace, tmp_path_factory
) -> None:
    """The workspace may carry any link, so what it points to stays out of the message."""
    away = tmp_path_factory.mktemp("elsewhere").resolve()
    (away / "real_target_name").mkdir()
    data = ws.root / "branches" / "data"
    data.mkdir(parents=True)
    (data / "link.parquet").symlink_to(away / "real_target_name")
    ws.loans([1])
    message = _refusal_for(ws, "data/link.parquet")
    assert "outside the directories it may read" in message
    assert "real_target_name" not in message and str(away) not in message


def test_a_link_then_dot_dot_is_asked_about_where_it_leads(ws: Workspace, tmp_path_factory) -> None:
    """``data/link/../probe`` is beyond when the link is: its text must not decide."""
    away = tmp_path_factory.mktemp("elsewhere").resolve()
    (away / "child").mkdir()
    data = ws.root / "branches" / "data"
    data.mkdir(parents=True)
    (data / "link").symlink_to(away / "child")
    ws.loans([1])
    absent = _refusal_for(ws, "data/link/../probe")
    (away / "probe").mkdir()
    assert _refusal_for(ws, "data/link/../probe") == absent


@pytest.mark.parametrize("env_var", ["FLUID_DUCKDB_ALLOWED_DIRS", "FLUID_UPSTREAM_CONTRACTS"])
def test_a_directory_in_an_allowed_root_is_still_read_as_its_files(
    ws: Workspace, tmp_path_factory, monkeypatch: pytest.MonkeyPatch, env_var: str
) -> None:
    root = tmp_path_factory.mktemp("shared").resolve()
    _write_parquet(root / "branches" / "part-0.parquet", [1])
    ws.upstream(_upstream_contract([_expose("branches", str(root / "branches"))]))
    ws.loans([1])
    monkeypatch.setenv(env_var, str(root))
    assert ws.check() == []


def test_a_directory_in_the_workspace_is_still_read_as_its_files(ws: Workspace) -> None:
    ws.upstream(_upstream_contract([_expose("branches", "data/branches")]))
    _write_parquet(ws.root / "branches" / "data" / "branches" / "part-0.parquet", [1])
    ws.loans([1])
    assert ws.check() == []


@pytest.mark.parametrize(
    "path, expected",
    [
        ("{{ env.BRANCH_DB_PASSWORD }}/branches.parquet", "looks like a credential"),
        ("{{ env.BRANCH_DIR_UNSET }}/branches.parquet", "is not set"),
    ],
    ids=["credential-shaped", "unset"],
)
def test_the_env_refusals_of_the_consumes_resolver_hold(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, path: str, expected: str
) -> None:
    monkeypatch.setenv("BRANCH_DB_PASSWORD", str(ws.root))
    monkeypatch.delenv("BRANCH_DIR_UNSET", raising=False)
    ws.upstream(_upstream_contract([_expose("branches", path)]))
    ws.loans([1])
    message = _not_executed(ws.check())
    assert expected in message
    assert str(ws.root) not in message.replace(str(ws.root / "branches"), "")


def test_the_overlay_of_the_run_is_read_with_the_upstream(ws: Workspace) -> None:
    ws.loans([1])
    _write_parquet(ws.root / "branches" / "prod" / "branches.parquet", [1])
    ws.upstream(_upstream_contract([_expose("branches", "data/branches.parquet")]))
    overlay = {
        "exposes": [
            {"exposeId": "branches", "binding": {"location": {"path": "prod/branches.parquet"}}}
        ]
    }
    (ws.root / "branches" / "overlays").mkdir()
    (ws.root / "branches" / "overlays" / "prod.yaml").write_text(yaml.safe_dump(overlay), "utf-8")
    assert "has not been built here" in _not_executed(ws.check())  # no overlay: data/ is empty
    assert ws.check(env="prod") == []


# ── nothing is resolved when no rule needs it ───────────────────────────────


def test_a_listed_values_rule_resolves_no_reference(ws: Workspace) -> None:
    ws.loans([1, 2])
    listed = {**RULE, "id": "listed", "description": "branch_id valid values: 1, 2."}
    assert ws.check([listed]) == []  # no workspace, no upstream: nothing was looked up


def test_rule_references_follows_the_engines_own_dispatch() -> None:
    columns = [
        {"name": "branch_id", "labels": {"references": "example.branches_v1.branch_id"}},
        {"name": "member_id", "labels": {"references": "example.members_v1.member_id"}},
        {"name": "note"},
    ]
    rules = [
        {"type": "valid_values", "selector": "branch_id"},
        {"type": "valid_values", "selector": "branch_id,member_id,note"},
        {"type": "validity", "selector": "member_id"},
        {"type": "valid_values", "selector": "branch_id", "validValues": ["a"]},
        {"type": "completeness", "selector": "branch_id"},
    ]
    assert rule_references(rules, columns) == [
        ("example.branches_v1", "branch_id"),
        ("example.members_v1", "member_id"),
    ]
    assert rule_references([{"type": "uniqueness", "selector": "branch_id"}], columns) == []


# ── the real CLI, as the issue runs it ───────────────────────────────────────


def _cli_env(data: Path, root: Path) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    for drop in ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION"):
        env.pop(drop, None)
    env.update(
        FLUID_DATA_DIR=str(data),
        FLUID_DUCKDB_ALLOWED_DIRS=str(data),
        FLUID_UPSTREAM_CONTRACTS=str(root),
    )
    return env


def _fluid(cwd: Path, env: Dict[str, str], *argv: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
    )


def test_two_products_apply_and_test_through_the_cli(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    data = root / "data"
    data.mkdir()
    up, down = root / "branches", root / "loans"
    up.mkdir()
    down.mkdir()
    sites = _upstream_contract(
        [_expose("branches", "{{ env.FLUID_DATA_DIR }}/branches/branches.parquet")]
    )
    sites["builds"] = [
        {
            "id": "load_branches",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1 AS branch_id UNION ALL SELECT 2"},
        }
    ]
    (up / "contract.fluid.yaml").write_text(yaml.safe_dump(sites), encoding="utf-8")
    loans = _upstream_contract([_expose("loans", "{{ env.FLUID_DATA_DIR }}/loans/loans.parquet")])
    loans["id"] = "example.loans_v1"
    loans["metadata"]["layer"] = "Silver"
    loans["consumes"] = [{"productId": UPSTREAM_ID, "exposeId": "branches"}]
    loans["builds"] = [
        {
            "id": "load_loans",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {
                "sql": "SELECT 1 AS branch_id UNION ALL SELECT 2 UNION ALL SELECT 9 "
                "UNION ALL SELECT NULL"
            },
        }
    ]
    column = loans["exposes"][0]["contract"]["schema"][0]
    column["labels"] = {"references": f"{UPSTREAM_ID}.branch_id"}
    loans["exposes"][0]["contract"]["dq"] = {"rules": [dict(RULE, severity="warn")]}
    (down / "contract.fluid.yaml").write_text(yaml.safe_dump(loans), encoding="utf-8")

    env = _cli_env(data, root)
    assert _fluid(up, env, "apply", "contract.fluid.yaml", "--yes").returncode == 0
    assert _fluid(down, env, "apply", "contract.fluid.yaml", "--yes").returncode == 0
    run = _fluid(down, env, "test", "contract.fluid.yaml", "--output", "json")
    out = run.stdout + run.stderr
    assert "this platform cannot look up another product's table" not in out, out
    assert "1 value(s) missing" in out, out

    # Without the consumes[] entry, the same rule reads nothing outside the product.
    loans.pop("consumes")
    loans["metadata"]["layer"] = "Bronze"
    (down / "contract.fluid.yaml").write_text(yaml.safe_dump(loans), encoding="utf-8")
    run = _fluid(down, env, "test", "contract.fluid.yaml", "--output", "json")
    out = run.stdout + run.stderr
    assert f"{UPSTREAM_ID} is not this product and consumes[] does not list it" in out, out
    assert "value(s) missing" not in out, out
