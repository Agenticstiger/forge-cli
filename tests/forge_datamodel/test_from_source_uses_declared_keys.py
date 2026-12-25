# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid forge data-model from-source`` uses what the catalog declares: keys and classifications.

The catalogs here are written down in the test. No catalog and no model is called.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli.validate import run_on_contract_dict
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.agents.logical_agent import LogicalAgent
from fluid_build.copilot.catalog.models import (
    CatalogColumn,
    CatalogForeignKey,
    CatalogScope,
    CatalogTable,
)
from fluid_build.copilot.schemas.osi import OSIRelationship
from fluid_build.copilot.store.backends.null import NullBackend
from fluid_build.forge_datamodel.emit.validator import FluidContractValidator
from fluid_build.forge_datamodel.from_catalog.pipeline import run_from_catalog
from fluid_build.output_ports.mcp.drivers.base import EngineDriver
from fluid_build.policy.column_selection import tagged_columns

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _in_a_folder_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A forge writes its checkpoints to ``.fluid`` in the working folder, not in the checkout."""
    monkeypatch.chdir(tmp_path)


def _key(name: Optional[str], columns: List[str], target: str, to: List[str]) -> CatalogForeignKey:
    return CatalogForeignKey(
        constraint_name=name, from_columns=columns, to_table=target, to_columns=to
    )


def _table(
    name: str,
    *columns: str,
    primary: str = "",
    keys: Any = (),
    classes: Any = None,
    not_read: Any = (),
) -> CatalogTable:
    return CatalogTable(
        fqn=f"library.lending.{name}",
        database="library",
        schema="lending",
        name=name,
        columns=[
            CatalogColumn(
                name=column, data_type="STRING", classifications=(classes or {}).get(column, [])
            )
            for column in columns
        ],
        primary_key_columns=primary.split(),
        foreign_keys=list(keys),
        not_read=list(not_read),
    )


class _Catalog:
    def __init__(self, *tables: CatalogTable, name: str = "bigquery", reads: bool = True) -> None:
        self.name, self.reads_foreign_keys, self._tables = name, reads, tables

    def list_tables(self, scope: CatalogScope) -> List[CatalogTable]:
        return list(self._tables)

    def get_table(self, fqn: str) -> CatalogTable:
        return next(table for table in self._tables if table.fqn == fqn)


READERS = _table("readers", "card", "full_name", primary="card")
BOOKS = _table("books", "shelf", "book_no", "title", primary="shelf book_no")


def _forge(folder: Path, *tables: CatalogTable, technique: str = "flat", **catalog: Any) -> Any:
    return run_from_catalog(
        StageSession(store=NullBackend(), workspace_root=folder),
        name="library",
        adapter=_Catalog(*tables, **catalog),
        scope=CatalogScope(database="library", schema="lending"),
        technique=technique,
    ).coordinator


def _relationships(result: Any) -> Dict[str, Any]:
    return {
        r.name: (r.from_, tuple(r.from_columns), r.to, tuple(r.to_columns))
        for r in result.logical.osi.relationships
    }


def _in_contract(contract: Dict[str, Any], expose: str) -> Dict[str, Any]:
    found = next(e for e in contract["exposes"] if e["exposeId"] == expose)
    return {r["name"]: r for r in found["semantics"].get("relationships") or []}


def _lines(caplog: pytest.LogCaptureFixture, holding: str) -> List[str]:
    return [r.getMessage() for r in caplog.records if holding in r.getMessage()]


class TestDeclaredKeys:
    def test_a_key_on_a_column_that_does_not_end_in_id(self, tmp_path: Path) -> None:
        key = _key("loans.taken_by", ["reader"], "library.lending.readers", ["card"])
        result = _forge(tmp_path, READERS, _table("loans", "loan_no", "reader", keys=[key]))

        assert _relationships(result) == {"taken_by": ("loans", ("reader",), "readers", ("card",))}
        written = _in_contract(result.contract, "loans")["taken_by"]
        assert (written["to"], written["fromColumns"], written["toColumns"]) == (
            "readers",
            ["reader"],
            ["card"],
        )
        assert run_on_contract_dict(copy.deepcopy(result.contract))[1] == 0

    @pytest.mark.parametrize("columns", [("place", "copy_no"), ("a_place", "b_copy")])
    def test_a_key_of_two_columns_is_one_relationship(self, tmp_path: Path, columns: Any) -> None:
        # Sorted by name, the second pair of columns would each point at the wrong one.
        key = _key("copy", list(columns), "library.lending.books", ["shelf", "book_no"])
        result = _forge(tmp_path, BOOKS, _table("loans", "loan_no", *columns, keys=[key]))

        written = _in_contract(result.contract, "loans")["copy"]
        pairs = dict(zip(written["fromColumns"], written["toColumns"], strict=True))
        assert pairs == {columns[0]: "shelf", columns[1]: "book_no"}

    @pytest.mark.parametrize("names", [("lent", "returned"), (None, None), ("same", "same")])
    def test_two_keys_to_one_table_are_two_relationships(self, tmp_path: Path, names: Any) -> None:
        keys = [
            _key(names[0], ["reader"], "library.lending.readers", ["card"]),
            _key(names[1], ["returned_by"], "library.lending.readers", ["card"]),
        ]
        loans = _table("loans", "loan_no", "reader", "returned_by", keys=keys)
        result = _forge(tmp_path, READERS, loans)

        written = _in_contract(result.contract, "loans").values()
        assert sorted(r["fromColumns"] for r in written) == [["reader"], ["returned_by"]]
        semantics = next(e for e in result.contract["exposes"] if e["exposeId"] == "loans")
        entities = [e["name"] for e in semantics["semantics"]["entities"]]
        assert len(entities) == len(set(entities))
        assert run_on_contract_dict(copy.deepcopy(result.contract))[1] == 0

    @pytest.mark.parametrize("name", ["SYS_CONSTRAINT_0b1c", "loans.fk$1", ""])
    def test_a_name_the_warehouse_made_up_is_not_used(self, tmp_path: Path, name: str) -> None:
        key = _key(name, ["reader"], "library.lending.readers", ["card"])
        result = _forge(tmp_path, READERS, _table("loans", "loan_no", "reader", keys=[key]))
        assert list(_relationships(result)) == ["loans_to_readers"]

    @pytest.mark.parametrize("technique", ["flat", "dimensional", "data_vault_2"])
    def test_every_technique_has_it(self, tmp_path: Path, technique: str) -> None:
        key = _key("taken_by", ["reader"], "library.lending.readers", ["card"])
        loans = _table("loans", "loan_no", "reader", primary="loan_no", keys=[key])
        result = _forge(tmp_path, READERS, loans, technique=technique)

        assert ("loans", ("reader",), "readers", ("card",)) in _relationships(result).values()
        if technique == "data_vault_2":
            (link,) = result.logical.dv2.links
            assert [(k.column1, k.column2) for k in link.join_keys] == [("reader", "card")]
        if technique == "dimensional":
            assert [f.name for f in result.logical.dimensional.facts] == ["fact_loans"]
            assert "reader" in result.logical.dimensional.facts[0].foreign_keys

    @pytest.mark.parametrize("to", [("readers", "books"), ("readers", "readers")])
    def test_two_keys_that_share_a_column_both_stay(self, tmp_path: Path, to: Any) -> None:
        shelves = [_table(name, "branch", "no", primary="branch no") for name in dict.fromkeys(to)]
        keys = [
            _key("first", ["branch", "one"], f"library.lending.{to[0]}", ["branch", "no"]),
            _key("second", ["branch", "two"], f"library.lending.{to[1]}", ["branch", "no"]),
        ]
        loans = _table("loans", "loan_no", "branch", "one", "two", keys=keys)
        result = _forge(tmp_path, *shelves, loans)

        written = _in_contract(result.contract, "loans")
        assert {name: set(r["fromColumns"]) for name, r in written.items()} == {
            "first": {"branch", "one"},
            "second": {"branch", "two"},
        }

    @pytest.mark.parametrize("technique", ["flat", "dimensional", "data_vault_2"])
    def test_a_key_of_a_table_to_itself(self, tmp_path: Path, technique: str) -> None:
        key = _key("part_of", ["whole"], "library.lending.shelves", ["shelf_no"])
        shelves = _table("shelves", "shelf_no", "whole", primary="shelf_no", keys=[key])
        result = _forge(tmp_path, READERS, shelves, technique=technique)

        assert _relationships(result) == {
            "part_of": ("shelves", ("whole",), "shelves", ("shelf_no",))
        }
        if technique == "data_vault_2":
            # A link joins two hubs at least, and the validator refuses one with a single hub.
            assert result.logical.dv2.links == []
        assert (
            FluidContractValidator()
            .validate(logical=result.logical, contract=result.contract)
            .passes_schema
        )
        assert run_on_contract_dict(copy.deepcopy(result.contract))[1] == 0

    @pytest.mark.parametrize("technique", ["flat", "dimensional"])
    def test_each_key_is_an_entity_of_its_own_name(self, tmp_path: Path, technique: str) -> None:
        # dbt keeps the first of two entities with one name, and drops the other key.
        keys = [
            _key("lent", ["reader"], "library.lending.readers", ["card"]),
            _key("returned", ["returned_by"], "library.lending.readers", ["card"]),
        ]
        loans = _table("loans", "loan_no", "reader", "returned_by", primary="loan_no", keys=keys)
        result = _forge(tmp_path, READERS, loans, technique=technique)

        for expose in result.contract["exposes"]:
            names = [entity["name"] for entity in expose["semantics"]["entities"]]
            assert len(names) == len(set(names)), names


class TestDeclaredBesideGuessed:
    MEMBERS = _table("members", "member_id", primary="member_id")

    def test_a_declared_column_is_not_guessed_as_well(self, tmp_path: Path) -> None:
        key = _key("taken_by", ["member_id"], "library.lending.readers", ["card"])
        loans = _table("loans", "loan_no", "member_id", keys=[key])
        result = _forge(tmp_path, READERS, self.MEMBERS, loans)
        assert _relationships(result) == {
            "taken_by": ("loans", ("member_id",), "readers", ("card",))
        }

    def test_the_other_columns_still_are_and_the_run_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        key = _key("taken_by", ["reader"], "library.lending.readers", ["card"])
        loans = _table("loans", "loan_no", "reader", "member_id", keys=[key])
        with caplog.at_level(logging.WARNING):
            result = _forge(tmp_path, READERS, self.MEMBERS, loans)

        assert set(_relationships(result)) == {"taken_by", "loans_to_members"}
        (line,) = _lines(caplog, "guessed")
        assert "loans.member_id" in line and "reader" not in line
        said = {r.name: r.description for r in result.logical.osi.relationships}
        assert said["taken_by"].startswith("Declared in the catalog")

    @pytest.mark.parametrize("table", ["loans", "LOANS"])
    def test_a_guess_does_not_join_a_declared_key_without_a_name(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, table: str
    ) -> None:
        key = _key("SYS_CONSTRAINT_1", ["taken_by"], "library.lending.members", ["member_id"])
        loans = _table(table, "loan_no", "taken_by", "member_id", keys=[key])
        with caplog.at_level(logging.WARNING):
            result = _forge(tmp_path, self.MEMBERS, loans)

        assert sorted(_relationships(result).values()) == [
            (table, ("member_id",), "members", ("member_id",)),
            (table, ("taken_by",), "members", ("member_id",)),
        ]
        assert len(_in_contract(result.contract, "loans")) == 2
        (line,) = _lines(caplog, "guessed")
        assert f"{table}.member_id" in line and "taken_by" not in line

    def test_a_long_list_of_guesses_is_counted(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        many = [_table(f"loans_{n}", "loan_no", "member_id") for n in range(9)]
        with caplog.at_level(logging.WARNING):
            _forge(tmp_path, self.MEMBERS, *many)

        (line,) = _lines(caplog, "guessed")
        assert line.startswith("from-source: 9 ") and "and 4 more" in line
        assert "loans_4.member_id" in line and "loans_5.member_id" not in line

    def test_a_key_to_a_table_that_is_not_there(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        key = _key("taken_by", ["member_id"], "library.people.readers", ["card"])
        loans = _table("loans", "loan_no", "member_id", keys=[key])
        with caplog.at_level(logging.WARNING):
            result = _forge(tmp_path, self.MEMBERS, loans)

        # No relationship, and no guess in its place.
        assert _relationships(result) == {}
        (line,) = _lines(caplog, "not part of this model")
        assert "loans.member_id to library.people.readers" in line

    def test_a_key_with_sides_of_unequal_length(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        key = _key("odd", ["reader", "branch"], "library.lending.readers", ["card"])
        loans = _table("loans", "loan_no", "reader", "branch", keys=[key])
        with caplog.at_level(logging.WARNING):
            result = _forge(tmp_path, READERS, loans)

        assert _relationships(result) == {}
        (line,) = _lines(caplog, "not read from")
        assert "some or all foreign keys of loans" in line


class TestAModelThatWritesItsOwn:
    """What a language model writes is edited here by hand; none is called."""

    LOANS = _table(
        "loans",
        "loan_no",
        "reader",
        "shelf",
        keys=[_key("taken_by", ["reader"], "library.lending.readers", ["card"])],
    )

    def _written(self, folder: Path, edit: Any) -> Any:
        agent = LogicalAgent()
        built = agent._modeler.from_tables

        def from_tables(session: Any, **given: Any) -> Any:
            draft = built(session, **given)
            edit(draft.osi)
            return draft

        agent._modeler.from_tables = from_tables  # type: ignore[method-assign]
        logical = agent.from_catalog(
            StageSession(store=NullBackend(), workspace_root=folder),
            name="library",
            adapter=_Catalog(READERS, self.LOANS),
            scope=CatalogScope(database="library", schema="lending"),
            technique="dimensional",
        )
        return {
            r.name: (r.from_, tuple(r.from_columns), r.to, tuple(r.to_columns))
            for r in logical.osi.relationships
        }

    @pytest.mark.parametrize(
        ("readers", "loans"), [("dim_readers", "fact_loans"), ("Readers", "LOANS")]
    )
    def test_datasets_of_another_name(self, tmp_path: Path, readers: str, loans: str) -> None:
        def edit(osi: Any) -> None:
            osi.relationships = []
            for dataset in osi.datasets:
                dataset.name = dataset.source = readers if dataset.name == "readers" else loans

        assert self._written(tmp_path, edit) == {
            "taken_by": (loans, ("reader",), readers, ("card",))
        }

    def test_the_declared_key_stands_and_what_contradicts_it_goes(self, tmp_path: Path) -> None:
        def edit(osi: Any) -> None:
            osi.relationships = [
                OSIRelationship(name=name, from_="loans", to="readers", **columns)
                for name, columns in {
                    "Taken_By": {"from_columns": ["loan_no"], "to_columns": ["full_name"]},
                    "wrong": {"from_columns": ["reader"], "to_columns": ["full_name"]},
                    "wider": {"from_columns": ["reader", "shelf"], "to_columns": ["card"]},
                    "empty": {},
                    "of_its_own": {"from_columns": ["shelf"], "to_columns": ["full_name"]},
                }.items()
            ]

        assert self._written(tmp_path, edit) == {
            "taken_by": ("loans", ("reader",), "readers", ("card",)),
            "of_its_own": ("loans", ("shelf",), "readers", ("full_name",)),
        }

    @pytest.mark.parametrize("left_out", ["table", "column"])
    def test_a_key_without_a_place_is_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, left_out: str
    ) -> None:
        def edit(osi: Any) -> None:
            if left_out == "table":
                osi.datasets = [d for d in osi.datasets if d.name != "readers"]
            for dataset in osi.datasets:
                if left_out == "column":
                    dataset.fields = [f for f in dataset.fields if f.name != "reader"]

        with caplog.at_level(logging.WARNING):
            assert self._written(tmp_path, edit) == {}
        (line,) = _lines(caplog, "not in this model")
        assert "loans.reader to readers" in line


class TestWhatWasNotRead:
    @pytest.mark.parametrize(
        ("catalog", "not_read", "said"),
        [
            ({}, [], "lineage; glossary terms."),
            ({"reads": False, "name": "glue"}, [], "lineage; glossary terms; foreign keys."),
            ({}, ["foreign keys"], "some or all foreign keys of loans"),
            ({}, ["primary keys", "foreign keys"], "some or all primary keys of loans"),
        ],
        ids=["all keys", "no keys there", "refused", "both refused"],
    )
    def test_one_line_names_it(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        catalog: Dict[str, Any],
        not_read: List[str],
        said: str,
    ) -> None:
        with caplog.at_level(logging.WARNING):
            result = _forge(tmp_path, _table("loans", "loan_no", not_read=not_read), **catalog)

        (line,) = _lines(caplog, "not read from")
        assert said in line and catalog.get("name", "bigquery") in line
        assert result.contract["exposes"]


class TestClassifications:
    def _contract(self, folder: Path, classes: Any, technique: str = "flat") -> Dict[str, Any]:
        readers = _table("readers", "card", "full_name", primary="card", classes=classes)
        contract: Dict[str, Any] = _forge(folder, readers, technique=technique).contract
        return contract

    @staticmethod
    def _columns(contract: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        return {c["name"]: c for e in contract["exposes"] for c in e["contract"]["schema"]}

    @pytest.mark.parametrize("technique", ["flat", "data_vault_2"])
    def test_a_column_keeps_its_own(self, tmp_path: Path, technique: str) -> None:
        contract = self._contract(tmp_path, {"full_name": ["PII", "NAME"]}, technique)

        columns = self._columns(contract)
        assert columns["full_name"]["labels"] == {"catalogClassification": "NAME,PII"}
        assert "labels" not in columns["card"]
        assert run_on_contract_dict(copy.deepcopy(contract))[1] == 0

    @pytest.mark.parametrize("technique", ["flat", "data_vault_2"])
    @pytest.mark.parametrize("other", ["books", "dim_readers", "fact_readers"])
    def test_a_column_has_none_of_another_table(
        self, tmp_path: Path, other: str, technique: str
    ) -> None:
        readers = _table("readers", "card", "name", primary="card", classes={"name": ["PII"]})
        others = _table(other, "book_no", "name", primary="book_no")
        contract = _forge(tmp_path, readers, others, technique=technique).contract

        labelled = [
            expose["exposeId"]
            for expose in contract["exposes"]
            for column in expose["contract"]["schema"]
            if "labels" in column
        ]
        assert labelled == ["sat_readers_details" if technique == "data_vault_2" else "readers"]

    @pytest.mark.parametrize("word", ["PII", "restricted", "public", "none"])
    def test_it_restricts_nothing_and_opens_nothing(self, tmp_path: Path, word: str) -> None:
        """Beside a classification, everything that acts is as it is without one."""
        plain = self._contract(tmp_path, None)
        labelled = self._contract(tmp_path, {"full_name": [word], "card": [word]})
        for contract in (plain, labelled):
            # What the owner of the contract states: one column masked, one selected by its tag.
            columns = self._columns(contract)
            columns["full_name"]["sensitivity"] = "pii"
            columns["card"]["tags"] = ["restricted-to-staff"]

        for contract in (plain, labelled):
            (expose,) = contract["exposes"]
            assert EngineDriver._compute_pii_columns(expose) == {"full_name"}
            assert tagged_columns(expose, "restricted-to-staff") == ("card",)
            assert tagged_columns(expose, word.lower()) == ()
        for column in self._columns(labelled).values():
            labels = column.pop("labels")
            assert labels == {"catalogClassification": word}
        labelled["labels"].pop("catalogClassifications")
        assert labelled == plain
        assert "agentPolicy" not in str(plain) and "accessPolicy" not in str(labelled)


class TestNamesThatMeet:
    """Combinations of names and keys that a run over generated catalogs found."""

    @staticmethod
    def _entities(contract: Dict[str, Any]) -> List[List[str]]:
        return [
            [entity["name"].casefold() for entity in expose["semantics"].get("entities") or []]
            for expose in contract["exposes"]
        ]

    @pytest.mark.parametrize("technique", ["flat", "dimensional"])
    @pytest.mark.parametrize(
        "tables",
        [
            # The primary entity of ``loans`` is called ``book``, as the table its key leads to.
            [
                _table("book", "id", "title", primary="id"),
                _table(
                    "loans",
                    "book_id",
                    "code",
                    primary="book_id",
                    keys=[_key("fk", ["code"], "library.lending.book", ["title"])],
                ),
            ],
            # A key bears the name of the table that both keys lead to.
            [
                _table("reader", "id", primary="id"),
                _table(
                    "loan",
                    "one",
                    "two",
                    keys=[
                        _key("other", ["one"], "library.lending.reader", ["id"]),
                        _key("reader", ["two"], "library.lending.reader", ["id"]),
                    ],
                ),
            ],
            # Two tables with a guessed key to a third, and none that is declared.
            [
                _table("reader", "reader_id", primary="reader_id"),
                _table("fine", "reader_id", "code"),
                _table("loan", "reader_id", "code"),
            ],
            # Two tables whose keys point both ways, and one to itself.
            [
                _table(
                    "reader",
                    "id",
                    "code",
                    primary="id",
                    keys=[
                        _key(None, ["code"], "library.lending.loan", ["id"]),
                        _key(None, ["code"], "library.lending.reader", ["id"]),
                    ],
                ),
                _table(
                    "loan",
                    "id",
                    "code",
                    primary="id",
                    keys=[_key(None, ["code"], "library.lending.reader", ["id"])],
                ),
            ],
        ],
        ids=["primary", "named as its table", "all guessed", "both ways"],
    )
    def test_no_entity_name_stands_twice(
        self, tmp_path: Path, tables: List[CatalogTable], technique: str
    ) -> None:
        result = _forge(tmp_path, *tables, technique=technique, name="library")

        for names in self._entities(result.contract):
            assert len(names) == len(set(names)), names
        declared = sum(len(table.foreign_keys) for table in tables)
        kept = [r for r in result.logical.osi.relationships if r.declared]
        assert len(kept) == declared
        assert run_on_contract_dict(copy.deepcopy(result.contract))[1] == 0

    def test_tables_that_differ_in_letter_case_only(self, tmp_path: Path) -> None:
        key = _key("taken_by", ["who"], "library.lending.reader", ["id"])
        tables = [
            _table("reader", "id", "name", primary="id", classes={"name": ["PII"]}),
            _table("READER", "id", "name", primary="id", classes={"name": ["PHI"]}),
            _table("loan", "loan_no", "who", keys=[key]),
        ]
        result = _forge(tmp_path, *tables, technique="data_vault_2")

        assert _relationships(result) == {"taken_by": ("loan", ("who",), "reader", ("id",))}
        flat = _forge(tmp_path, *tables).contract
        labels = {
            expose["semantics"]["name"]: column["labels"]["catalogClassification"]
            for expose in flat["exposes"]
            for column in expose["contract"]["schema"]
            if "labels" in column
        }
        assert labels == {"reader": "PII", "READER": "PHI"}

    def test_keys_of_such_tables_with_one_name(self, tmp_path: Path) -> None:
        key = _key("same", ["who"], "library.lending.reader", ["id"])
        tables = [_table(name, "who", keys=[key]) for name in ("shelf", "loan", "LOAN")]
        result = _forge(tmp_path, READERS, _table("reader", "id", primary="id"), *tables)

        found = sorted(r[0] for r in _relationships(result).values())
        assert found == ["LOAN", "loan", "shelf"]
