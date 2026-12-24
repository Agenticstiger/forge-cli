# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid init --discover`` on a database, for real: a SQLite file, and a server that refuses.

DuckDB's extensions are needed. Where one cannot be installed the test skips, except in the CI
job that sets ``FLUID_REQUIRE_DUCKDB`` (the DuckDB version legs): there it fails.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli.discover import get_discoverer
from fluid_build.cli.discover.sqlite import sqlite_path

pytestmark = pytest.mark.unit


def _require_extension(kind: str) -> None:
    required = os.environ.get("FLUID_REQUIRE_DUCKDB") == "1"
    if required:
        import duckdb
    else:
        duckdb = pytest.importorskip("duckdb")
    try:
        with duckdb.connect() as probe:
            probe.execute(f"INSTALL {kind}; LOAD {kind}")
    except duckdb.Error as exc:
        if required:
            raise
        raise pytest.skip.Exception(
            f"the {kind} extension is not installable here (offline)"
        ) from exc


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "1000")
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)


def _library(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE loans (loan_id INTEGER PRIMARY KEY AUTOINCREMENT, member TEXT NOT NULL)"
        )
        db.execute("CREATE TABLE books (title TEXT, price REAL)")
        db.execute("CREATE VIEW recent AS SELECT * FROM loans")
        db.execute("INSERT INTO loans (member) VALUES ('Ada'), ('Ben')")
    db.close()
    return path


def test_each_table_is_one_contract_that_validates_and_runs(tmp_path: Path, capfd) -> None:
    _require_extension("sqlite")
    _library(tmp_path / "library.db")

    assert main(["init", "--discover", "sqlite:///library.db", "--yes"]) == 0

    said = capfd.readouterr().out
    assert "FLUID_DUCKDB_ALLOWED_DIRS" not in said
    written = sorted(path.name for path in tmp_path.glob("contract.*.fluid.yaml"))
    assert written == ["contract.main_books.fluid.yaml", "contract.main_loans.fluid.yaml"]
    contract = yaml.safe_load((tmp_path / written[1]).read_text(encoding="utf-8"))
    assert contract["id"] == "bronze.library.main_loans"
    source = contract["builds"][0]["properties"]["source"]
    assert source["kind"] == "sqlite" and source["connection"] == {"path": "library.db"}
    assert main(["validate", written[1]]) == 0
    assert main(["apply", written[1], "--yes"]) == 0, capfd.readouterr().out[-3000:]


def test_a_file_elsewhere_is_named_whole_and_what_apply_needs_is_said(
    tmp_path: Path, capfd
) -> None:
    _require_extension("sqlite")
    db = _library(tmp_path / "elsewhere" / "library.db")

    assert main(["init", "--discover", f"sqlite:///{db}", "--dir", "product", "--yes"]) == 0

    assert "FLUID_DUCKDB_ALLOWED_DIRS" in capfd.readouterr().out
    contract = yaml.safe_load(
        (tmp_path / "product" / "contract.main_books.fluid.yaml").read_text(encoding="utf-8")
    )
    connection = contract["builds"][0]["properties"]["source"]["connection"]
    assert connection == {"path": str(db.resolve())}


def test_a_file_in_the_folder_of_the_contracts_is_named_from_where_apply_runs(
    tmp_path: Path, capfd
) -> None:
    _require_extension("sqlite")
    _library(tmp_path / "contracts" / "library.db")

    source = "sqlite:///contracts/library.db"
    assert main(["init", "--discover", source, "--dir", "contracts", "--yes"]) == 0

    contract = "contracts/contract.main_books.fluid.yaml"
    assert "path: contracts/library.db" in (tmp_path / contract).read_text(encoding="utf-8")
    assert main(["apply", contract, "--yes"]) == 0, capfd.readouterr().out[-3000:]


def test_names_apply_cannot_read_are_left_out_and_two_never_share_a_file(
    tmp_path: Path, capfd
) -> None:
    _require_extension("sqlite")
    names = ['x"; DROP TABLE loans; --', "../../escaped", "it's"]
    with sqlite3.connect(tmp_path / "library.db") as db:
        for name in names:
            quoted = name.replace('"', '""')
            db.execute(f'CREATE TABLE "{quoted}" (title TEXT)')
        db.execute('CREATE TABLE books ("a""; --" TEXT)')
        db.execute("CREATE TABLE books_ (title TEXT)")
    db.close()

    streams = get_discoverer("sqlite:///library.db").discover("sqlite:///library.db")
    assert [s.name for s in streams] == ["main.books", "main.books_"]
    assert streams[0].columns[0].name == 'a"; --'

    capfd.readouterr()
    assert main(["init", "--discover", "sqlite:///library.db", "--dir", "out", "--yes"]) == 0
    written = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "out").iterdir()}
    assert sorted(written) == ["contract.main_books.fluid.yaml", "contract.main_books_2.fluid.yaml"]
    assert len({yaml.safe_load(text)["id"] for text in written.values()}) == 2
    assert capfd.readouterr().out.count("left out the table") == 3


@pytest.mark.parametrize(
    ("uri", "why"),
    [
        ("sqlite:///missing.db", "does not exist"),
        ("sqlite:///shed", "is a folder"),
        ("sqlite:///notes.txt", "is no SQLite database"),
        ("sqlite:///:memory:", "names no file"),
        ("sqlite://", "names no file"),
        ("sqlite://host/library.db", "names a host or a user"),
        ("sqlite:///library.db?mode=rwc", "has a query string"),
    ],
)
def test_what_names_no_database_file_is_refused_and_nothing_is_written(
    tmp_path: Path, capfd, uri: str, why: str
) -> None:
    (tmp_path / "notes.txt").write_text("the garden shed", encoding="utf-8")
    (tmp_path / "shed").mkdir()
    before = sorted(tmp_path.rglob("*"))

    assert main(["init", "--discover", uri, "--yes"]) != 0

    said = " ".join("".join(capfd.readouterr()).split())
    assert why in said and "Traceback" not in said
    assert sorted(tmp_path.rglob("*")) == before


def test_three_slashes_are_relative_and_four_absolute() -> None:
    assert sqlite_path("sqlite:///data/library.db") == "data/library.db"
    assert sqlite_path("sqlite:////data/library.db") == "/data/library.db"


@pytest.mark.parametrize(("kind", "scheme"), [("postgres", "postgresql"), ("mysql", "mysql")])
def test_a_server_that_refuses_is_named_as_that(kind: str, scheme: str, capfd) -> None:
    """It said "Unknown secret storage found: 'local_file'", before it had connected."""
    _require_extension(kind)

    assert main(["init", "--discover", f"{scheme}://reader@127.0.0.1:1/library", "--yes"]) != 0

    said = "".join(capfd.readouterr())
    assert "secret storage" not in said
    assert "onnect" in said and "127.0.0.1" in said
