# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The plan-time guard for a table the module created earlier with lower case columns.

The module writes a plain column name in upper case. A table it created before, with quoted lower
case columns, that no build has recreated, would lose its mask half way through the apply, so the
module reads the table's columns at plan time and refuses the plan, naming the statements that
rename the columns. These tests pin the data source, its postcondition, the dependencies that make
the table and its mask attachments wait for it, and the text of the refusal. The live behaviour
is in ``test_snowflake_column_guard_live.py``.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from typing import Any, Dict

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import build_module, render_tofu_json
from fluid_build.iac.naming import TofuExpr, safe_ident
from fluid_build.iac.providers import snowflake_columns
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

from .test_iac_tofu_validate import _tofu_init_or_skip

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_CID = safe_ident("library.loans")
_APPLICATION = "snowflake_table_column_masking_policy_application"
_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}
_DATA_TYPE = "snowflake_tables"


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _table_key(table: str = "LOANS", database: str = "LIBRARY_DB", schema: str = "CIRC") -> str:
    return safe_ident(f"{_CID}_{database}_{schema}_{table}")


def _contract(
    names=("book_id", "member_email", "branch"),
    table: str = "LOANS",
    database: str = "LIBRARY_DB",
    schema: str = "CIRC",
) -> Dict[str, Any]:
    """A library's loan table with a masked column and a row filter."""
    book, email, branch = names
    return {
        "id": "library.loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": schema, "table": table},
                    "principals": {"group:volunteers": "VOLUNTEER"},
                },
                "contract": {
                    "schema": [
                        {"name": book, "type": "integer", "required": True},
                        {"name": email, "type": "string", "sensitivity": "pii"},
                        {"name": branch, "type": "string"},
                    ]
                },
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": "group:volunteers",
                                "columns": [email],
                                "access": "mask",
                                "mask": "last_four",
                            }
                        ],
                        "rowFilters": [
                            {"principal": "group:volunteers", "where": f"{branch} = 'NORTH'"}
                        ],
                    }
                },
            }
        ],
    }


def _plugin() -> SnowflakeIacPlugin:
    return get_iac_plugin("snowflake")  # type: ignore[return-value]


def _data(contract: Dict[str, Any]) -> Dict[str, Any]:
    """Every data source the module reads: the guards beside the account's region and each role
    the contract names, which have tests of their own."""
    return _plugin().emit_data(copy.deepcopy(contract), [])


def _guards(contract: Dict[str, Any]) -> Dict[str, Any]:
    """The guards alone, as the plugin merges them with the other data sources."""
    return {kind: found for kind, found in _data(contract).items() if kind == _DATA_TYPE}


def _resources(contract: Dict[str, Any]) -> Dict[str, Any]:
    return _plugin().emit(copy.deepcopy(contract), [])


def _only_guard(contract: Dict[str, Any]) -> Dict[str, Any]:
    data = _guards(contract)
    assert list(data) == [_DATA_TYPE], data
    assert len(data[_DATA_TYPE]) == 1, data
    return next(iter(data[_DATA_TYPE].values()))


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(_plugin(), copy.deepcopy(contract)))


def _condition(guard: Dict[str, Any]) -> str:
    return guard["lifecycle"]["postcondition"][0]["condition"]


def _message(guard: Dict[str, Any]) -> str:
    return guard["lifecycle"]["postcondition"][0]["error_message"]


# ---------------------------------------------------------------------------- when there is none


def test_an_upper_case_contract_has_no_guard() -> None:
    contract = _contract(("BOOK_ID", "MEMBER_EMAIL", "BRANCH"))
    assert _guards(contract) == {}
    assert _DATA_TYPE not in _module(contract).get("data", {})


def test_the_region_check_the_role_checks_and_a_guard_are_all_in_the_modules_data() -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["region"] = "AWS_US_EAST_1"
    data = _data(contract)
    assert sorted(data) == ["snowflake_account_roles", "snowflake_current_account", _DATA_TYPE]
    assert len(data[_DATA_TYPE]) == 1
    assert list(data["snowflake_account_roles"]) == [f"{_CID}_role_VOLUNTEER"]


def test_an_upper_case_contract_module_is_the_fixture_and_has_no_guard() -> None:
    from .test_snowflake_column_names import _FIXTURE, _upper

    text = build_module(_plugin(), _upper())
    assert text == _FIXTURE.read_text(encoding="utf-8")
    assert _DATA_TYPE not in json.loads(text).get("data", {})


def test_a_name_that_only_exists_quoted_has_no_guard() -> None:
    contract = _contract(("due date", "Loan.Due", "café"))
    contract["exposes"][0].pop("policy")
    assert _guards(contract) == {}


def test_a_view_has_no_guard() -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["format"] = "snowflake_view"
    contract["exposes"][0]["binding"]["location"] = {
        "database": "LIBRARY_DB",
        "schema": "CIRC",
        "view": "LOANS_V",
        "statement": "SELECT 1 AS book_id",
    }
    assert _guards(contract) == {}


def test_a_glue_iceberg_expose_has_no_guard() -> None:
    contract = _contract()
    contract["exposes"][0].pop("policy")
    contract["exposes"][0]["binding"]["format"] = "iceberg"
    location = contract["exposes"][0]["binding"]["location"]
    location.update(
        {"catalog": "glue", "account": "123456789012", "iam_role_arn": "arn:aws:iam::1:role/r"}
    )
    assert _guards(contract) == {}


def test_a_contract_with_no_snowflake_expose_has_no_guard() -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["platform"] = "aws"
    assert snowflake_columns.guards(contract) == {}


# ---------------------------------------------------------------------------- the data source


def test_one_guard_per_affected_table_with_every_field() -> None:
    contract = _contract()
    data = _guards(contract)
    name = f"{_table_key()}_columns_guard"
    assert list(data) == [_DATA_TYPE]
    assert list(data[_DATA_TYPE]) == [name]
    guard = data[_DATA_TYPE][name]
    schema_key = safe_ident(f"{_CID}_LIBRARY_DB_CIRC")
    db_key = safe_ident(f"{_CID}_LIBRARY_DB")
    assert guard["like"] == "LOANS"
    assert guard["with_parameters"] is False
    assert guard["in"] == [{"schema": f"${{snowflake_schema.{schema_key}.fully_qualified_name}}"}]
    assert isinstance(guard["in"][0]["schema"], TofuExpr)
    assert guard["depends_on"] == [f"snowflake_database.{db_key}", f"snowflake_schema.{schema_key}"]
    assert set(guard) == {"like", "in", "with_parameters", "depends_on", "lifecycle"}
    post = guard["lifecycle"]["postcondition"]
    assert len(post) == 1 and set(post[0]) == {"condition", "error_message"}


def test_two_tables_get_two_guards_and_an_unaffected_one_none() -> None:
    contract = _contract()
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "returns"
    second["binding"]["location"]["table"] = "RETURNS"
    third = copy.deepcopy(contract["exposes"][0])
    third["exposeId"] = "fines"
    third["binding"]["location"]["table"] = "FINES"
    for col in third["contract"]["schema"]:
        col["name"] = col["name"].upper()
    third.pop("policy")
    contract["exposes"].extend([second, third])
    names = set(_guards(contract)[_DATA_TYPE])
    assert names == {
        f"{_table_key('LOANS')}_columns_guard",
        f"{_table_key('RETURNS')}_columns_guard",
    }


def test_the_condition_is_an_expression_and_reads_the_describe_output() -> None:
    guard = _only_guard(_contract())
    condition = _condition(guard)
    assert isinstance(condition, TofuExpr)
    assert condition == (
        '${length([for t in self.tables : t if t.show_output[0].name == "LOANS" && '
        'length([for c in ["book_id", "member_email", "branch"] : c if '
        "contains([for d in t.describe_output : d.name], c) && "
        "!contains([for d in t.describe_output : d.name], upper(c))]) > 0]) == 0}"
    )


def test_only_the_lower_case_declared_names_are_listed() -> None:
    contract = _contract(("BOOK_ID", "member_email", "Branch"))
    guard = _only_guard(contract)
    assert '["member_email", "Branch"]' in _condition(guard)
    assert "BOOK_ID" not in _condition(guard)
    assert "BOOK_ID" not in _message(guard)


def test_a_quoted_only_name_is_not_listed_beside_a_plain_one() -> None:
    contract = _contract(("book_id", "due date", "BRANCH"))
    contract["exposes"][0].pop("policy")
    guard = _only_guard(contract)
    assert '["book_id"]' in _condition(guard)
    assert "due date" not in _condition(guard)


def test_the_message_names_the_table_the_columns_and_every_statement() -> None:
    guard = _only_guard(_contract())
    assert _message(guard) == (
        '"LIBRARY_DB"."CIRC"."LOANS" holds columns the module now writes in upper case, as a '
        "build does: book_id, member_email, branch. The module never renames a column. Rename "
        "them once with the statements below, then run the apply again:\n"
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "book_id" TO "BOOK_ID";\n'
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "member_email" TO "MEMBER_EMAIL";\n'
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "branch" TO "BRANCH";'
    )
    assert not isinstance(_message(guard), TofuExpr)


def test_the_statements_double_a_quote_in_a_name() -> None:
    contract = _contract(("book_id", "member_email", "branch"), table='LOA"NS')
    contract["exposes"][0].pop("policy")
    message = _message(_only_guard(contract))
    assert (
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOA""NS" RENAME COLUMN "book_id" TO "BOOK_ID";' in message
    )


# ---------------------------------------------------------------------------- the like pattern


@pytest.mark.parametrize(
    ("table", "like"),
    [
        ("LOANS", "LOANS"),
        ("LOAN_V2", "LOAN\\_V2"),
        ("100%", "100\\%"),
        ("A\\B", "A\\\\B"),
        ("a_b%c\\d", "a\\_b\\%c\\\\d"),
    ],
)
def test_the_like_pattern_escapes_a_backslash_an_underscore_and_a_percent(
    table: str, like: str
) -> None:
    contract = _contract(table=table)
    contract["exposes"][0].pop("policy")
    guard = _only_guard(contract)
    assert guard["like"] == like
    assert f"t.show_output[0].name == {json.dumps(table)}" in _condition(guard).replace(
        "$${", "${"
    ).replace("%%{", "%{")


# ---------------------------------------------------------------------------- where it reads


def test_a_referenced_schema_is_read_by_its_quoted_literal() -> None:
    contract = _contract()
    contract["packaging"] = {"mode": "shared", "pool": "library-pool"}
    guard = _only_guard(contract)
    assert guard["in"] == [{"schema": '"LIBRARY_DB"."CIRC"'}]
    assert not isinstance(guard["in"][0]["schema"], TofuExpr)
    assert "depends_on" not in guard


def test_a_referenced_schema_in_an_owned_database_waits_for_the_database() -> None:
    contract = _contract()
    contract["packaging"] = {
        "mode": "isolated",
        "containers": {"schema": "shared"},
        "pool": "library-pool",
    }
    guard = _only_guard(contract)
    assert guard["in"] == [{"schema": '"LIBRARY_DB"."CIRC"'}]
    assert guard["depends_on"] == [f"snowflake_database.{safe_ident(f'{_CID}_LIBRARY_DB')}"]


def test_a_literal_that_is_not_a_plain_identifier_is_refused_like_the_others() -> None:
    contract = _contract(database='LIB"RARY')
    contract["packaging"] = {"mode": "shared", "pool": "library-pool"}
    with pytest.raises(Exception):
        _guards(contract)


# ---------------------------------------------------------------------------- the ordering


def test_the_table_and_its_mask_applications_wait_for_the_guard() -> None:
    contract = _contract()
    resources = _resources(contract)
    key = _table_key()
    address = f"data.{_DATA_TYPE}.{key}_columns_guard"
    assert address in resources["snowflake_table"][key]["depends_on"]
    applications = resources[_APPLICATION]
    assert applications
    for body in applications.values():
        assert address in body["depends_on"]


def test_the_iceberg_table_waits_for_its_guard_too() -> None:
    contract = _contract()
    contract["exposes"][0].pop("policy")
    contract["exposes"][0]["binding"]["format"] = "iceberg"
    contract["exposes"][0]["binding"].update(_MANAGED)
    resources = _resources(contract)
    key = _table_key()
    address = f"data.{_DATA_TYPE}.{key}_columns_guard"
    assert address in resources["snowflake_iceberg_table"][key]["depends_on"]
    assert _only_guard(contract)["like"] == "LOANS"


def test_an_unguarded_table_gets_no_new_dependency() -> None:
    contract = _contract(("BOOK_ID", "MEMBER_EMAIL", "BRANCH"))
    resources = _resources(contract)
    assert "depends_on" not in resources["snowflake_table"][_table_key()]
    for body in resources[_APPLICATION].values():
        assert all(not d.startswith("data.") for d in body.get("depends_on", []))


def test_the_dependency_is_added_once() -> None:
    resources = _resources(_contract())
    depends = resources["snowflake_table"][_table_key()]["depends_on"]
    assert len(depends) == len(set(depends))


def test_the_guard_data_source_names_match_the_dependencies_in_the_rendered_module() -> None:
    document = _module(_contract())
    key = _table_key()
    name = f"{key}_columns_guard"
    assert name in document["data"][_DATA_TYPE]
    assert f"data.{_DATA_TYPE}.{name}" in document["resource"]["snowflake_table"][key]["depends_on"]


# ---------------------------------------------------------------------------- the strings


def test_an_iceberg_table_is_guarded_and_its_statements_name_it() -> None:
    contract = _contract()
    contract["exposes"][0].pop("policy")
    contract["exposes"][0]["binding"]["format"] = "iceberg"
    contract["exposes"][0]["binding"].update(_MANAGED)
    message = _message(_only_guard(contract))
    assert 'RENAME COLUMN "book_id" TO "BOOK_ID";' in message
    assert '"LIBRARY_DB"."CIRC"."LOANS"' in message


def test_a_name_with_a_quote_a_template_and_non_ascii_text_is_escaped_in_the_module() -> None:
    names = ('a"b', "${x}_y", "%{y}_z")
    # The columns are quoted-only names, so add plain ones to have a guard at all.
    contract = _contract(("book_id", "member_email", "branch"), table="T${t}%{u}é")
    contract["exposes"][0].pop("policy")
    contract["exposes"][0]["contract"]["schema"].extend(
        {"name": n, "type": "string"} for n in names
    )
    text = build_module(_plugin(), copy.deepcopy(contract))
    document = json.loads(text)
    guard = next(iter(document["data"][_DATA_TYPE].values()))
    condition = guard["lifecycle"]["postcondition"][0]["condition"]
    message = guard["lifecycle"]["postcondition"][0]["error_message"]
    # Every `${` or `%{` of contract text is the escaped form; the one real interpolation is the
    # wrapper of the condition itself, which starts the string.
    assert condition.startswith("${length(") and condition.endswith("}")
    body = condition[2:-1]
    assert "${" not in body.replace("$${", "")
    assert "%{" not in body.replace("%%{", "")
    assert "T$${t}%%{u}é" in body
    assert "$${" in message and "%%{" in message
    assert "${" not in message.replace("$${", "")
    assert "%{" not in message.replace("%%{", "")
    # The document holds no raw template of contract text anywhere else.
    scrubbed = text.replace("$${", "").replace("%%{", "")
    for raw in ("${t}", "${x}", "%{u}", "%{y}"):
        assert raw not in scrubbed.replace("${snowflake_", "")


def test_the_literal_helper_quotes_and_escapes() -> None:
    assert snowflake_columns._hcl_string('a"b') == '"a\\"b"'
    assert snowflake_columns._hcl_string("a\\b") == '"a\\\\b"'
    assert snowflake_columns._hcl_string("${x}") == '"$${x}"'
    assert snowflake_columns._hcl_string("%{y}") == '"%%{y}"'
    assert snowflake_columns._hcl_string("café") == '"café"'
    assert snowflake_columns._hcl_string("a\nb") == '"a\\nb"'


# ---------------------------------------------------------------------------- the provider


def test_the_provider_enables_the_tables_data_source_and_keeps_the_list_sorted() -> None:
    flags = _plugin().provider_block()["preview_features_enabled"]
    assert "snowflake_tables_datasource" in flags
    assert flags == sorted(flags)
    assert len(flags) == len(set(flags))


def test_the_rendered_module_enables_the_flag() -> None:
    document = _module(_contract())
    assert (
        "snowflake_tables_datasource"
        in document["provider"]["snowflake"]["preview_features_enabled"]
    )


# ---------------------------------------------------------------------------- names


@pytest.mark.parametrize("bad", ["LO\nANS", "LO\x1bANS", "LO\bANS", "LO\u2028ANS"])
@pytest.mark.parametrize("where", ["table", "schema", "database"])
def test_a_guarded_name_with_a_control_character_is_refused(bad: str, where: str) -> None:
    kwargs = {where: bad}
    contract = _contract(**kwargs)
    contract["exposes"][0].pop("policy")
    with pytest.raises(UnsupportedBindingError) as caught:
        snowflake_columns.guards(contract)
    assert caught.value.kind == "snowflake-name-invalid"
    assert where in str(caught.value)
    assert f"location.{where}" in " ".join(caught.value.remediation)


def test_an_unguarded_table_with_an_odd_name_is_not_judged_by_the_guard() -> None:
    contract = _contract(("BOOK_ID", "MEMBER_EMAIL", "BRANCH"), table="LO\nANS")
    assert snowflake_columns.guards(contract) == {}


def test_a_printable_non_ascii_name_is_accepted() -> None:
    contract = _contract(table="Pr\u00eats", schema="Biblioth\u00e8que")
    contract["exposes"][0].pop("policy")
    guard = _only_guard(contract)
    assert "Pr\u00eats" in _condition(guard)
    assert '"LIBRARY_DB"."Biblioth\u00e8que"."Pr\u00eats"' in _message(guard)


# ---------------------------------------------------------------------------- tofu validate


@pytest.mark.skipif(shutil.which("tofu") is None, reason="tofu binary not installed")
def test_a_guarded_module_passes_tofu_validate(tmp_path) -> None:
    from fluid_build.iac.module import write_dependency_lock

    contract = _contract()
    contract["exposes"][0]["contract"]["schema"][0]["name"] = "book_id"
    (tmp_path / "main.tf.json").write_text(build_module(_plugin(), contract), encoding="utf-8")
    write_dependency_lock(_plugin(), tmp_path)
    _tofu_init_or_skip(tmp_path)
    done = subprocess.run(
        [shutil.which("tofu") or "tofu", "validate", "-no-color"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr or done.stdout


def test_render_keeps_the_condition_unescaped_apart_from_contract_text() -> None:
    document = {"x": {"c": TofuExpr("${length([]) == 0}"), "m": "${secret}"}}
    rendered = json.loads(render_tofu_json(document))
    assert rendered["x"]["c"] == "${length([]) == 0}"
    assert rendered["x"]["m"] == "$${secret}"


def test_a_reserved_word_column_is_renamed_to_its_quoted_upper_case_name() -> None:
    contract = _contract(("account", "member_email", "branch"))
    contract["exposes"][0].pop("policy")
    assert (
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "account" TO "ACCOUNT";'
        in _message(_only_guard(contract))
    )


def test_a_quoted_name_in_a_rename_target_doubles_its_quote_like_the_source() -> None:
    contract = _contract(("a$b", "member_email", "branch"))
    contract["exposes"][0].pop("policy")
    assert 'RENAME COLUMN "a$b" TO "A$B";' in _message(_only_guard(contract))
