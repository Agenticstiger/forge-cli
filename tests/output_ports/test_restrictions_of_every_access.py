# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The MCP output port serves no column that a restriction names, whatever its ``access``.

``deny``, ``mask`` and ``allow`` restrict a column alike: the port reads with its own account and
knows neither the platform's masks nor its column grants. Each route a client has is run on a
real DuckDB: sample, the governed query (measure, metric, dimension, filter), query_sql.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.output_ports.mcp._handlers import (  # noqa: E402
    tool_query,
    tool_query_sql,
    tool_sample,
)
from fluid_build.output_ports.mcp.drivers import build_driver  # noqa: E402
from fluid_build.output_ports.mcp.drivers.base import EngineDriver  # noqa: E402
from fluid_build.output_ports.mcp.query_compiler import QueryValidationError  # noqa: E402
from fluid_build.policy.column_selection import ColumnSelectionError  # noqa: E402
from tests.output_ports._serve_harness import serve_runner  # noqa: E402

STAFF = "group:desk@library.example.com"
#: The restricted column's values: nothing a client gets back may hold one.
CARDS = ("CARD-1001", "CARD-2002", "CARD-3003")

by_access = pytest.mark.parametrize(
    "access",
    [
        {"access": "deny"},
        {"access": "mask", "mask": "last_four"},
        {"access": "mask", "mask": "nullify"},
        {"access": "allow"},
        {"access": "ALLOW"},
        {},
    ],
    ids=["deny", "mask", "nullify", "allow", "upper-case", "no-access"],
)
by_selector = pytest.mark.parametrize(
    "selector", [{"columns": ["card"]}, {"columns": ["CARD"]}, {"tag": "personal"}]
)


def _serve(tmp_path: Path, restrictions: List[Dict[str, Any]], **policy: Any) -> SimpleNamespace:
    loans = tmp_path / "loans.csv"
    rows = [
        f"{i},{card},{shelf},{i * 10}"
        for i, (card, shelf) in enumerate(zip(CARDS, "AAB", strict=True))
    ]
    loans.write_text("\n".join(["loan_id,card,shelf,days", *rows]) + "\n", encoding="utf-8")
    expose = {
        "exposeId": "loans",
        "kind": "table",
        "contract": {
            "schema": [
                {"name": "loan_id"},
                {"name": "card", "tags": ["personal"]},
                {"name": "shelf"},
                {"name": "days"},
            ]
        },
        "semantics": {
            "measures": [
                {"name": "total_days", "agg": "sum", "expr": "days"},
                {"name": "last_card", "agg": "max", "expr": "card"},
                {"name": "cards", "agg": "count_distinct", "expr": "card"},
            ],
            "dimensions": [
                {"name": "shelf", "type": "categorical", "expr": "shelf"},
                {"name": "holder", "type": "categorical", "expr": "card"},
            ],
            "metrics": [
                {"name": "loan_days", "type": "simple", "measure": "total_days"},
                {"name": "newest_card", "type": "simple", "measure": "last_card"},
            ],
        },
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": str(loans), "table": "loans"},
        },
        "policy": {"authz": {"columnRestrictions": restrictions}, **policy},
    }
    contract = {"exposes": [expose]}
    driver = build_driver(expose=expose, contract=contract)
    return SimpleNamespace(
        expose=expose,
        contract=contract,
        caller_attributes={"principal": STAFF},
        policy=SimpleNamespace(max_sample_rows=100),
        query_timeout_seconds=None,
        get_driver=lambda: driver,
    )


def _restriction(selector: Dict[str, Any], access: Dict[str, Any]) -> Dict[str, Any]:
    return {"principal": STAFF, **selector, **access}


def _holds_a_card(payload: Any) -> bool:
    return any(card in json.dumps(payload, default=str) for card in CARDS)


@by_access
@by_selector
def test_sample_leaves_the_column_out(tmp_path, selector, access):
    payload = tool_sample(_serve(tmp_path, [_restriction(selector, access)]), {"limit": 5})
    assert payload["columns"] == ["loan_id", "shelf", "days"]
    assert len(payload["rows"]) == 3 and not _holds_a_card(payload)


@by_access
@by_selector
@pytest.mark.parametrize(
    "arguments",
    [
        {"measure": "last_card"},
        {"measure": "cards"},
        {"metric": "newest_card"},
        {"metric": "loan_days", "dimensions": ["holder"]},
        {"metric": "loan_days", "filters": {"card": "CARD-1001"}},
        {"metric": "loan_days", "filters": {"holder": "CARD-1001"}},
    ],
    ids=["measure", "count", "metric", "dimension", "filter", "filter-by-dimension"],
)
def test_the_governed_query_refuses_it(tmp_path, selector, access, arguments):
    state = _serve(tmp_path, [_restriction(selector, access)])
    with pytest.raises(QueryValidationError, match="(?i)card|holder"):
        tool_query(state, arguments)


@by_access
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT card FROM loans",
        "SELECT card AS x FROM loans",
        'SELECT "CARD" FROM loans',
        "SELECT loan_id FROM loans WHERE card = 'CARD-1001'",
        "SELECT loan_id FROM loans ORDER BY card",
        "SELECT count(*) FROM loans GROUP BY card",
    ],
)
def test_query_sql_refuses_it(tmp_path, access, sql):
    state = _serve(tmp_path, [_restriction({"columns": ["card"]}, access)])
    with pytest.raises(QueryValidationError, match="(?i)card"):
        tool_query_sql(state, {"sql": _on_the_table(state, sql)})


@by_access
def test_query_sql_reads_the_other_columns_only(tmp_path, access):
    state = _serve(tmp_path, [_restriction({"columns": ["card"]}, access)])
    payload = tool_query_sql(state, {"sql": _on_the_table(state, "SELECT * FROM loans")})
    assert payload["rows"] and not _holds_a_card(payload)


def _on_the_table(state: SimpleNamespace, sql: str) -> str:
    return sql.replace("FROM loans", f"FROM {state.get_driver().descriptor().table_reference}")


@by_access
def test_the_other_columns_are_served_as_before(tmp_path, access):
    state = _serve(tmp_path, [_restriction({"columns": ["card"]}, access)])
    payload = tool_query(state, {"metric": "loan_days", "dimensions": ["shelf"]})
    assert {row["shelf"]: float(row["loan_days"]) for row in payload["rows"]} == {
        "A": 10.0,
        "B": 20.0,
    }


@by_access
def test_an_expose_with_every_column_restricted_is_refused(tmp_path, access):
    columns = ["loan_id", "card", "shelf", "days"]
    state = _serve(tmp_path, [_restriction({"columns": columns}, access)])
    with pytest.raises(QueryValidationError, match="Every column this expose declares"):
        tool_sample(state, {"limit": 5})
    with pytest.raises(QueryValidationError):
        tool_query(state, {"metric": "loan_days"})


def test_without_a_restriction_the_column_is_served(tmp_path):
    payload = tool_sample(_serve(tmp_path, []), {"limit": 5})
    assert "card" in payload["columns"] and _holds_a_card(payload)


_ADDRESS = {
    "name": "Address",
    "type": "struct",
    "fields": [{"name": "city"}, {"name": "geo", "type": "struct", "fields": [{"name": "lat"}]}],
}


def _restricted(columns: Any = None, masking: Any = None, schema: Any = None) -> set:
    """The columns the port leaves out for one ``deny`` restriction or one ``masking``."""
    schema = [{"name": "id"}, _ADDRESS, {"name": "addresses"}] if schema is None else schema
    expose: Dict[str, Any] = {"contract": {"schema": schema}, "policy": {}}
    if columns:
        restriction = {"principal": STAFF, "columns": columns, "access": "deny"}
        expose["policy"]["authz"] = {"columnRestrictions": [restriction]}
    if masking is not None:
        expose["policy"]["privacy"] = {"masking": masking}
    return EngineDriver._compute_restricted_columns(expose)


@pytest.mark.parametrize(
    "name",
    [
        "address.city",
        "Address.city",
        "address[element].city",
        '"address"."city"',
        "`Address`.city",
        "address:city",
        "address->'city'",
        "address['city']",
        "address[0].city",
        "address[*].city",
        "address[Element].geo.lat",
        "address[]",
        "address.",
        "address ",
        "city",
        "lat",
    ],
)
def test_a_nested_field_restricts_its_top_level_column(name):
    """Rows are projected by top-level columns: one that holds the field cannot stay."""
    assert _restricted([name]) == {name, "Address"}
    assert _restricted(masking=[{"column": name, "strategy": "hash"}]) == {name, "Address"}


def test_a_top_level_name_covers_itself_only():
    assert _restricted(["addresses"]) == {"addresses"}
    assert _restricted(["user.id"], schema=[{"name": "user"}, {"name": "user.id"}]) == {"user.id"}


@pytest.mark.parametrize(
    "name, others",
    [
        ("first-name", ["name", "first_name"]),
        ("First Name", ["name", "first_name"]),
        ("customer-id", ["id", "customer_id"]),
        ("email address", ["email", "email_address"]),
        ("customer.email", ["customer", "email"]),
        ("adress.id", ["id", "address"]),
        ("loans.card", ["card"]),
        ("metric.value", ["metric", "value"]),
    ],
)
def test_a_name_that_may_mean_another_column_is_not_guessed(name, others):
    with pytest.raises(ColumnSelectionError, match="not served"):
        _restricted([name], schema=[{"name": other} for other in others])


def test_a_path_goes_to_the_longest_column_it_starts_with():
    schema = [{"name": "user"}, {"name": "user.id"}]
    assert _restricted(["user.id.part"], schema=schema) == {"user.id.part", "user.id"}


@pytest.mark.parametrize("name", ["address.email", "address.email.city", "address.unknown"])
def test_a_field_its_column_does_not_declare_is_not_guessed(name):
    with pytest.raises(ColumnSelectionError, match="cannot be told"):
        _restricted([name], schema=[_ADDRESS, {"name": "email"}])


def test_a_column_that_declares_no_fields_takes_any_path_beside_no_column_of_that_name():
    schema = [{"name": "attrs"}, {"name": "key"}]
    assert _restricted(["attrs.size"], schema=schema) == {"attrs.size", "attrs"}
    assert _restricted(["attrs[key]"], schema=schema) == {"attrs[key]", "attrs"}


def test_a_column_goes_before_a_nested_field_of_the_same_name():
    contact = {"name": "contact", "type": "struct", "fields": [{"name": "emails"}]}
    schema = [{"name": "emails"}, contact]
    for name in ("emails", "emails[]", "[emails]", "EMAILS."):
        assert "contact" not in _restricted([name], schema=schema)
        assert "emails" in _restricted([name], schema=schema)


def test_a_path_whose_field_is_declared_is_no_guess():
    schema = [{"name": "city"}, _ADDRESS]
    assert _restricted(["address[element].city"], schema=schema) == {
        "address[element].city",
        "Address",
    }


@pytest.mark.parametrize("name", ["adress", "addr", "*", "email", "?", "home.address.city"])
def test_a_name_that_is_no_column_is_not_passed_over(name):
    """The column it means would be served: the expose is not."""
    for rules in ({"columns": [name]}, {"masking": [{"column": name, "strategy": "hash"}]}):
        with pytest.raises(ColumnSelectionError, match="not served") as refused:
            _restricted(**rules)
        assert repr(name) in str(refused.value)


def test_an_expose_that_declares_no_column_has_nothing_to_compare():
    assert _restricted(["email"], schema=[]) == {"email"}


@pytest.mark.parametrize(
    "masking",
    [{"column": "id", "strategy": "hash"}, ["id"], [{"columns": ["id"]}], [{"column": ""}], "id"],
)
def test_a_masking_that_cannot_be_read_is_not_passed_over(masking):
    with pytest.raises(ColumnSelectionError, match="masking is not a list of rules"):
        _restricted(masking=masking)


@pytest.mark.parametrize("masking", [None, [], {}])
def test_no_masking_restricts_nothing(masking):
    assert _restricted(masking=masking) == set()


def test_sample_compares_names_as_the_compiler_does(tmp_path):
    state = _serve(tmp_path, [_restriction({"columns": ["CARD"]}, {"access": "mask"})])
    driver = state.get_driver()
    driver._restricted_columns = {"STRASSE"}
    columns, rows = driver.project([{"Stra\u00dfe": "x", "id": 1}])
    assert columns == ("id",) and rows == ({"id": 1},)


_CRAD = {"authz": {"columnRestrictions": [{"columns": ["crad"], "access": "deny"}]}}
_ONE_MASK = {"privacy": {"masking": {"column": "card", "strategy": "hash"}}}


@pytest.mark.parametrize(
    "policy, said",
    [
        (_CRAD, "policy.authz.columnRestrictions[0] names 'crad'"),
        (_ONE_MASK, "policy.privacy.masking is not a list of rules"),
    ],
    ids=["restriction", "masking"],
)
def test_the_server_does_not_start_on_a_rule_it_cannot_apply(
    tmp_path, monkeypatch, capsys, policy, said
):
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        **_serve(tmp_path, []).contract,
    }
    for column in contract["exposes"][0]["contract"]["schema"]:
        column["type"] = "string"
    path = tmp_path / "contract.fluid.yaml"

    def serve(with_policy: Dict[str, Any], **how: bool) -> Any:
        contract["exposes"][0]["policy"] = with_policy
        path.write_text(yaml.safe_dump(contract), encoding="utf-8")
        return serve_runner(tmp_path, monkeypatch, capsys, path)(**how)

    code, err, started = serve(policy, checked=False)
    assert (code, started) == (2, []) and said in err
    code, err, started = serve({"authz": {"columnRestrictions": [_restriction_on_card("deny")]}})
    assert code == 0 and len(started) == 1, err


def _restriction_on_card(access: str) -> Dict[str, Any]:
    return _restriction({"columns": ["card"]}, {"access": access})
