# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` reads back the column tags apply sets on a Snowflake table, in the same
``tags`` row as the table's own tags."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _verify_snowflake_governance as gov
from fluid_build.iac.providers import snowflake_tags
from fluid_build.providers.snowflake.util.metadata import extract_snowflake_tags

from .test_verify_snowflake_governance import CONTRACT, QUALIFIED, FakeSnowflake

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]


class _FakeWithColumns(FakeSnowflake):
    """The verifier's reads, and the one that lists the tags set on a table's columns."""

    def __init__(self, column_tags: Optional[List[tuple]] = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.column_tags = column_tags if column_tags is not None else []

    def __call__(self, sql: str, params: Optional[List[Any]] = None) -> List[tuple]:
        if sql.startswith("SELECT COLUMN_NAME"):
            self.calls.append((sql, params))
            if self.refuse and sql.startswith(self.refuse):
                return super().__call__(sql, params)
            return self.column_tags
        return super().__call__(sql, params)

    def column_reads(self) -> List[tuple]:
        return [call for call in self.calls if call[0].startswith("SELECT COLUMN_NAME")]


def _classified() -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    schema = contract["exposes"][0]["contract"]["schema"]
    schema[0].update(
        {
            "name": "LOAN_ID",
            "sensitivity": "pii",
            "labels": {"pii-kind": "id"},
            "tags": ["key", "ids"],
        }
    )
    schema[1].update({"name": "EMAIL", "sensitivity": "restricted"})
    return contract


def _expected(contract: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    return snowflake_tags.expose_column_tags(contract, contract["exposes"][0])


def _rows(expected: Dict[str, Dict[str, str]]) -> List[tuple]:
    """``(column, tag, value, level)`` of tags set on the columns themselves."""
    return [
        (column, tag, value, "COLUMN")
        for column, tags in expected.items()
        for tag, value in tags.items()
    ]


def _table_rows(contract: Dict[str, Any]) -> List[tuple]:
    tags = extract_snowflake_tags(contract, contract["exposes"][0])
    return [(name, value, "TABLE") for name, value in tags.items() if value is not None]


def _tags_row(fake: _FakeWithColumns, contract: Dict[str, Any]) -> Dict[str, Any]:
    dims = gov.governance_dimensions(
        fake,
        expose=contract["exposes"][0],
        contract=contract,
        database="LIBRARY",
        qualified=QUALIFIED,
    )
    return dims["tags"]


def _fake(contract: Dict[str, Any], column_tags: List[tuple]) -> _FakeWithColumns:
    return _FakeWithColumns(column_tags=column_tags, tags=_table_rows(contract))


def test_the_expected_column_tags_follow_the_contract_columns() -> None:
    expected = _expected(_classified())
    assert list(expected) == ["LOAN_ID", "EMAIL"]
    assert expected["LOAN_ID"] == {
        "FLUID_SENSITIVITY": "pii",
        "PII_KIND": "id",
        "FLUID_TAGS": "ids,key",
    }
    assert expected["EMAIL"] == {"FLUID_SENSITIVITY": "restricted"}


def test_columns_that_carry_every_tag_pass_and_the_message_counts_both() -> None:
    contract = _classified()
    fake = _fake(contract, _rows(_expected(contract)))
    row = _tags_row(fake, contract)
    assert row["status"] == "pass", row
    assert "column" in row["message"] and "4" in row["message"]


def test_the_columns_are_read_once_from_the_all_columns_view_with_bound_parameters() -> None:
    contract = _classified()
    fake = _fake(contract, _rows(_expected(contract)))
    _tags_row(fake, contract)
    ((sql, params),) = fake.column_reads()
    assert sql.startswith("SELECT COLUMN_NAME, TAG_NAME, TAG_VALUE, LEVEL FROM TABLE(")
    assert '"LIBRARY".INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS(%s, %s)' in sql
    assert params == [QUALIFIED, "table"]
    assert "LOAN_ID" not in sql and "FLUID_SENSITIVITY" not in sql


def test_a_column_tag_the_column_lacks_fails_and_names_the_column_and_the_tag() -> None:
    contract = _classified()
    rows = [r for r in _rows(_expected(contract)) if r[:2] != ("LOAN_ID", "PII_KIND")]
    row = _tags_row(_fake(contract, rows), contract)
    assert row["status"] == "fail"
    messages = [f["message"] for f in row["findings"]]
    assert messages == ["column LOAN_ID: tag PII_KIND is not on the column (expected 'id')"]
    assert "1 tag(s)" in row["message"]


def test_a_column_tag_with_another_value_fails_and_names_both_values() -> None:
    contract = _classified()
    rows = [
        (c, t, "internal" if (c, t) == ("EMAIL", "FLUID_SENSITIVITY") else v, level)
        for c, t, v, level in _rows(_expected(contract))
    ]
    row = _tags_row(_fake(contract, rows), contract)
    assert row["status"] == "fail"
    assert [f["message"] for f in row["findings"]] == [
        "column EMAIL: tag FLUID_SENSITIVITY is 'internal', the contract gives 'restricted'"
    ]


def test_a_table_tag_and_a_column_tag_missing_are_both_reported_in_one_row() -> None:
    contract = _classified()
    table = [r for r in _table_rows(contract) if r[0] != "FLUID_PRODUCT_ID"]
    fake = _FakeWithColumns(column_tags=[], tags=table)
    row = _tags_row(fake, contract)
    assert row["status"] == "fail"
    assert len(row["findings"]) >= 5  # the table tag and the four column tags
    text = " ".join(f["message"] for f in row["findings"])
    assert "column LOAN_ID" in text and "column EMAIL" in text


def test_the_column_name_is_compared_exactly() -> None:
    contract = _classified()
    rows = [(c.lower(), t, v, level) for c, t, v, level in _rows(_expected(contract))]
    row = _tags_row(_fake(contract, rows), contract)
    assert row["status"] == "fail"
    assert any(f["message"].startswith("column LOAN_ID:") for f in row["findings"])


def test_the_tag_name_is_compared_upper_cased() -> None:
    contract = _classified()
    rows = [(c, t.lower(), v, level) for c, t, v, level in _rows(_expected(contract))]
    assert _tags_row(_fake(contract, rows), contract)["status"] == "pass"


def test_a_column_tag_a_person_added_is_not_a_finding() -> None:
    contract = _classified()
    rows = _rows(_expected(contract)) + [
        ("LOAN_ID", "TEAM_NOTE", "by hand", "COLUMN"),
        ("BRANCH", "TEAM_NOTE", "by hand", "COLUMN"),
    ]
    assert _tags_row(_fake(contract, rows), contract)["status"] == "pass"


def test_a_tag_a_column_only_inherits_from_its_table_is_not_a_tag_apply_set() -> None:
    contract = _classified()
    expected = _expected(contract)
    rows = _rows(expected)
    # The table carries the same tag with the same value; the column reads it as inherited.
    column, tag, value = "LOAN_ID", "PII_KIND", expected["LOAN_ID"]["PII_KIND"]
    rows = [r for r in rows if r[:2] != (column, tag)] + [(column, tag, value, "TABLE")]
    row = _tags_row(_fake(contract, rows), contract)
    assert row["status"] == "fail"
    assert [f["message"] for f in row["findings"]] == [
        f"column {column}: tag {tag} is not on the column (expected {value!r})"
    ]


def test_a_table_that_declares_no_column_tag_costs_no_extra_query() -> None:
    contract = copy.deepcopy(CONTRACT)
    contract["labels"] = {"cost-center": "cc-100"}
    fake = _FakeWithColumns(tags=_table_rows(contract))
    assert _tags_row(fake, contract)["status"] == "pass"
    assert fake.column_reads() == []


def test_a_table_that_declares_only_column_tags_gets_a_tags_row() -> None:
    contract = _classified()
    assert not contract.get("labels")
    row = _tags_row(_fake(contract, []), contract)
    assert row["status"] == "fail"
    assert any("column LOAN_ID" in f["message"] for f in row["findings"])


def test_a_refused_column_read_skips_the_row_and_says_which_read() -> None:
    contract = _classified()
    fake = _FakeWithColumns(tags=_table_rows(contract), refuse="SELECT COLUMN_NAME")
    row = _tags_row(fake, contract)
    assert row["status"] == "skip"
    assert "the columns' tags" in row["message"]


def test_a_view_that_apply_creates_is_checked_for_its_own_tags_and_no_column_tag() -> None:
    contract = _classified()
    expose = contract["exposes"][0]
    expose["binding"]["format"] = "snowflake_view"
    expose["binding"]["location"] = {
        "database": "LIBRARY",
        "schema": "LENDING",
        "view": "LOANS",
        "query": "SELECT 1 AS LOAN_ID",
    }
    fake = _FakeWithColumns(tags=_table_rows(contract))
    row = gov.governance_dimensions(
        fake,
        expose=expose,
        contract=contract,
        database="LIBRARY",
        qualified=QUALIFIED,
        relation="VIEW",
    )["tags"]
    assert row["status"] == "pass", row
    assert fake.column_reads() == []
    assert snowflake_tags.expose_column_tags(contract, expose) == {}


def test_a_cataloged_iceberg_table_is_read_for_its_column_tags() -> None:
    contract = _classified()
    binding = contract["exposes"][0]["binding"]
    binding["format"] = "iceberg"
    binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    fake = _fake(contract, _rows(_expected(contract)))
    assert _tags_row(fake, contract)["status"] == "pass"
    assert len(fake.column_reads()) == 1
    assert _expected(contract)


def test_an_iceberg_table_in_a_glue_catalog_is_skipped_without_a_read() -> None:
    contract = _classified()
    binding = contract["exposes"][0]["binding"]
    binding["format"] = "iceberg"
    binding["location"].update(
        {
            "catalog": "glue",
            "iam_role_arn": "arn:aws:iam::123456789012:role/library-reader",
            "account": "123456789012",
        }
    )
    fake = _FakeWithColumns(tags=[])
    row = _tags_row(fake, contract)
    assert row["status"] == "skip"
    assert fake.column_reads() == []
    assert snowflake_tags.expose_column_tags(contract, contract["exposes"][0]) == {}


def test_a_lower_case_plain_column_is_expected_by_the_upper_case_name_the_module_writes() -> None:
    contract = copy.deepcopy(CONTRACT)
    schema = contract["exposes"][0]["contract"]["schema"]
    schema[0].update({"sensitivity": "pii"})  # loan_id: the module writes and tags LOAN_ID
    assert snowflake_tags.expose_column_tags(contract, contract["exposes"][0]) == {
        "LOAN_ID": {"FLUID_SENSITIVITY": "pii"}
    }
    rows = _rows(_expected(contract))
    assert _tags_row(_fake(contract, rows), contract)["status"] == "pass"
    missing = _tags_row(_fake(contract, []), contract)
    assert missing["status"] == "fail"
    assert any(f["message"].startswith("column LOAN_ID:") for f in missing["findings"])


def test_a_column_name_with_a_format_character_is_not_printed_raw() -> None:
    contract = _classified()
    contract["exposes"][0]["contract"]["schema"][0]["name"] = "LOAN\u202eID"
    row = _tags_row(_fake(contract, []), contract)
    messages = " ".join(f["message"] for f in row["findings"])
    assert "\u202e" not in messages.replace("\\u202e", "")
    assert "column 'LOAN\\u202eID'" in messages


def test_a_refused_column_read_keeps_the_table_findings_and_says_it_was_not_read() -> None:
    contract = _classified()
    table = [r for r in _table_rows(contract) if r[0] != "FLUID_PRODUCT_ID"]
    fake = _FakeWithColumns(tags=table, refuse="SELECT COLUMN_NAME")
    row = _tags_row(fake, contract)
    assert row["status"] == "fail"
    messages = [f["message"] for f in row["findings"]]
    assert "tag FLUID_PRODUCT_ID is not on the table (expected 'library.loans')" in messages
    assert messages[-1].startswith("the columns' tags were not read (")
    assert row["message"] == "1 tag(s) are missing or differ; the columns' tags were not read"
