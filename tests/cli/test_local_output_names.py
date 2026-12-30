# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The commands that check a local output read that file or say that they could not.

DuckDB takes a path with ``*``, ``?`` or ``[`` for a pattern, and tells how a CSV file is
compressed by the name it opens.
"""

from __future__ import annotations

import gzip
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build.cli._diff_live import ERROR, compare_live  # noqa: E402
from fluid_build.cli.verify import _verify_local_file  # noqa: E402
from fluid_build.providers._duckdb_names import PlainNames  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
)
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402

pytestmark = pytest.mark.unit

RULE = {"id": "ids", "type": "completeness", "selector": "loan_id", "severity": "error"}
_LINKS = pytest.mark.skipif(os.name == "nt", reason="a link needs a right most accounts lack")
_NAMES = pytest.mark.skipif(os.name == "nt", reason="Windows allows no * or ? in a name")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


def _contract(path: str) -> Dict[str, Any]:
    return {
        "id": "library.loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {"platform": "local", "format": "csv", "location": {"path": path}},
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
        ],
    }


def _seen(project: Path, path: str) -> List[Optional[List[str]]]:
    """The columns verify, test and diff each see for ``path``; ``None`` for one that says it
    could not read the output. The rules of ``fluid test`` hold wherever the others can read it."""
    contract = _contract(path)
    expose = contract["exposes"][0]
    verify = _verify_local_file("loans", expose, "csv", project)
    provider = LocalValidationProvider({"base_dir": str(project)})
    try:
        schema = provider.get_resource_schema(expose)
    except Exception:  # noqa: BLE001 - said, whatever its type
        schema = None
    (diff,) = compare_live(contract, project).exposes
    issues = provider.run_quality_checks(expose, [RULE])
    readable = verify["status"] == "match"
    assert issues == [] or not readable, issues
    assert (verify["status"], diff.status == ERROR) in (("match", False), ("error", True))
    return [
        verify.get("actual_columns"),
        [field.name for field in schema.fields] if schema else None,
    ]


@_NAMES
@pytest.mark.parametrize("name", ["v[1].csv", "v?.csv", "v*.csv"])
@pytest.mark.parametrize("linked", [False, True], ids=["declared", "linked"])
def test_an_output_with_a_pattern_character_is_read(project: Path, name: str, linked: bool) -> None:
    (project / name).write_text("loan_id\n1\n")
    if linked:
        (project / "loans.csv").symlink_to(project / name)
    assert _seen(project, "loans.csv" if linked else name) == [["loan_id"], ["loan_id"]]


@_NAMES
@pytest.mark.parametrize(
    ("name", "other"), [("v[1].csv", "v1.csv"), ("v?.csv", "va.csv"), ("v*.csv", "va.csv")]
)
@pytest.mark.parametrize("linked", [False, True], ids=["declared", "linked"])
def test_a_file_the_pattern_matches_is_not_checked_instead(
    project: Path, name: str, other: str, linked: bool
) -> None:
    (project / name).write_text("loan_id\n1\n")
    (project / other).write_text("other\n1\n")
    if linked:
        (project / "loans.csv").symlink_to(project / name)
    path = "loans.csv" if linked else name
    assert _seen(project, path) == [None, None]
    provider = LocalValidationProvider({"base_dir": str(project)})
    assert provider.run_quality_checks(_contract(path)["exposes"][0], [RULE]) == []


@_NAMES
@pytest.mark.parametrize("folder", ["Proj [old]", "Proj ?", "Proj *"])
@pytest.mark.parametrize("name", ["loans.csv", "v[1].csv", "out/loans.csv"])
def test_a_project_folder_with_a_pattern_character_works(
    project: Path, folder: str, name: str
) -> None:
    home = project / folder
    (home / name).parent.mkdir(parents=True)
    (home / name).write_text("loan_id\n1\n")
    assert _seen(home, name) == [["loan_id"], ["loan_id"]]


@_NAMES
@pytest.mark.parametrize("spelled", ["v[[]1].csv", "v1.csv"])
def test_a_link_a_pattern_could_reach_opens_nothing(
    project: Path, tmp_path: Path, spelled: str
) -> None:
    (tmp_path / "members.csv").write_text("member\nada\n")
    (project / "v[1].csv").write_text("loan_id\n1\n")
    (project / spelled).symlink_to(tmp_path / "members.csv")
    for columns in _seen(project, "v[1].csv"):
        assert columns in (None, ["loan_id"])


def test_a_plain_name_stays_and_another_gets_a_link_that_goes_again(project: Path) -> None:
    plain, file = project.resolve() / "a.csv", project.resolve() / "v[1].csv.gz"
    file.write_text("loan_id\n1\n")
    with PlainNames() as names:
        assert names.file(str(plain)) == str(plain)
        assert names.pattern(str(project / "*.csv")) == str(project / "*.csv")
        link = Path(names.file(str(file)))
        assert not set("*?[") & set(str(link))
        assert link.name.endswith(".csv.gz")  # DuckDB tells the compression by it
        assert os.path.realpath(link) == str(file)
    assert not link.parent.exists()
    assert file.read_text() == "loan_id\n1\n"


@_LINKS
def test_the_name_that_is_given_tells_the_compression(project: Path) -> None:
    stored = project / "stored"
    stored.write_bytes(gzip.compress(b"loan_id\n1\n"))
    (project / "x[1].csv.gz").symlink_to(stored)
    with PlainNames() as names:
        assert names.file(str(project / "x[1].csv.gz")).endswith(".csv.gz")


def test_without_a_link_only_a_file_that_is_read_alone_keeps_its_name(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no right to make a link")

    monkeypatch.setattr(os, "symlink", refused)
    file = str(project / "v[1].csv")
    with PlainNames() as names:
        assert names.file(file, alone=True) == file
        with pytest.raises(DuckDBSandboxError, match="alone"):
            names.file(file)
        (project / "d[1]").mkdir()
        with pytest.raises(DuckDBSandboxError, match="alone"):
            names.pattern(str(project / "d[1]" / "*.csv"))


@_NAMES
def test_one_file_grants_that_file_and_not_its_folder(project: Path) -> None:
    file = project / "v[1].csv"
    file.write_text("loan_id\n1\n")
    none = DuckDBAllowlist.none()
    assert none.with_one_file(file, within=[project]) == none.with_paths(file)
    plain = project / "a.csv"
    assert none.with_one_file(plain, within=[project]) == none.with_declared(
        plain, within=[project]
    )
    with pytest.raises(DuckDBSandboxError):
        none.with_one_file(project.parent / "v[1].csv", within=[project])


@_NAMES
def test_a_rule_about_valid_data_reads_the_named_file(project: Path) -> None:
    (project / "v[1].csv").write_text("loan_id\n1\n")
    contract = {"fluidVersion": "0.7.7", "kind": "DataProduct", **_contract("v[1].csv")}
    contract["exposes"][0]["contract"]["invariants"] = [{"id": "positive", "check": "loan_id > 0"}]
    results = LocalValidationProvider({"base_dir": str(project)}).run_invariants(contract)
    assert results is not None
    assert [(r.rule_id, r.passed) for r in results] == [("positive", True)]


@_LINKS
@pytest.mark.parametrize(
    ("declared", "stored", "data"),
    [
        ("loans.csv.gz", "ab12", gzip.compress(b"loan_id\n1\n")),
        ("loans.csv", "ab12.gz", b"loan_id\n1\n"),
        ("loans.csv.gz", "ab12.gz", gzip.compress(b"loan_id\n1\n")),
        ("loans.csv", "ab12", b"loan_id\n1\n"),
    ],
    ids=["gzip-without-suffix", "text-with-suffix", "gzip", "text"],
)
def test_verify_takes_the_compression_from_the_declared_name(
    project: Path, declared: str, stored: str, data: bytes
) -> None:
    (project / stored).write_bytes(data)
    (project / declared).symlink_to(project / stored)
    found = _verify_local_file("loans", _contract(declared)["exposes"][0], "csv", project)
    assert found["status"] == "match", found
    assert found["actual_columns"] == ["loan_id"]
