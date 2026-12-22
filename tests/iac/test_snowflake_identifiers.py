# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake name that cannot be quoted is refused; one that differs quoted and unquoted is noted.

Every name the module writes goes between double quotes, into a resource body and into a
``tofu import`` id. A double quote or a control character in it would end the name early, so
``emit``, ``discover_imports`` and ``fluid validate`` refuse it, naming where it is. A legal
but awkward name must come out unchanged, and OpenTofu must read it as the literal text.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import build_module, render_tofu_json
from fluid_build.iac.providers import snowflake_identifiers
from fluid_build.iac.providers.snowflake import validate_snowflake_column_types
from fluid_build.iac.providers.snowflake_identifiers import (
    REFUSAL_KIND,
    identifier_problem,
    lower_case_name_notices,
    refuse_unquotable_names,
)

from .conftest import (
    function_action,
    planned_view_action,
    procedure_action,
    stream_action,
    task_action,
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ROLE = "arn:aws:iam::123456789012:role/shelf-snowflake"


# ---------------------------------------------------------------------------
# identifier_problem
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "LOANS",
        "loans",
        "ab.cd",
        "x y",
        "a$b",
        "{{ env.DB }}_x",
        "{{ env.DB }}",
        "{{ env.A }}{{ env.B }}",
        "${x}",
        "%{y}",
        "a\\b",
        "\\",
        "café 书",
        "a" * 255,
        # A name of spaces is legal text: Snowflake takes any non-empty text between double
        # quotes, so the check judges the characters and the length only.
        "   ",
        "a'b",
        "a;b",
        2024,
        0,
        "{{ env." + "X" * 400 + " }}",  # the placeholder is left out before the length
        "{{ env.DB }}" + "a" * 255,
    ],
)
def test_a_name_snowflake_can_quote_passes(name: Any) -> None:
    assert identifier_problem(name) is None


@pytest.mark.parametrize(
    "name, reason",
    [
        ("a" * 256, "256 characters long, more than 255"),
        ("{{ env.DB }}" + "a" * 256, "more than 255"),
        ('say "hi"', "double quote"),
        ('"', "double quote"),
        ('{{ env.DB }}_"x', "double quote"),
        ("a\tb", "control character (U+0009)"),
        ("a\nb", "control character (U+000A)"),
        ("a\rb", "control character (U+000D)"),
        ("a\x00b", "control character (U+0000)"),
        ("a\x1fb", "control character (U+001F)"),
        ("a\x7fb", "control character (U+007F)"),
        ("", "empty"),
        (True, "not text"),
        (False, "not text"),
        ({"name": "x"}, "not text"),
        (["x"], "not text"),
        (("x",), "not text"),
        (1.5, "not text"),
        (None, "not text"),
        (b"x", "not text"),
        pytest.param(10**5000, "not text", id="an-int-too-large-to-print"),
    ],
)
def test_a_name_snowflake_cannot_quote_is_named_with_its_reason(name: Any, reason: str) -> None:
    problem = identifier_problem(name)
    assert problem is not None and reason in problem


def test_a_name_of_255_characters_passes_and_256_does_not() -> None:
    assert identifier_problem("b" * 255) is None
    assert identifier_problem("b" * 256) is not None


def test_a_non_ascii_name_is_counted_in_characters_not_bytes() -> None:
    assert identifier_problem("é" * 255) is None


# ---------------------------------------------------------------------------
# contracts
# ---------------------------------------------------------------------------


def _expose(
    exposure_id: str = "loans",
    *,
    format: str = "snowflake_table",
    **location: Any,
) -> Dict[str, Any]:
    loc: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING"}
    if format == "snowflake_view":
        loc.update(view="LOANS_V", query="SELECT 1 AS LOAN_ID")
    else:
        loc["table"] = "LOANS"
    loc.update(location)
    return {
        "exposeId": exposure_id,
        "binding": {"platform": "snowflake", "format": format, "location": loc},
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
    }


def _contract(*exposes: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {"id": "library.loans", "name": "Library Loans", "exposes": list(exposes), **extra}


def _plugin() -> Any:
    return get_iac_plugin("snowflake")


def _refusal_of(call: Any) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        call()
    return caught.value


def _agree(contract: Dict[str, Any], where: str, reason: str, actions: Any = ()) -> None:
    """``emit``, ``discover_imports`` and the direct call refuse with the same text;
    ``fluid validate`` reports it when the name is not a planned one."""
    plugin = _plugin()
    calls = [
        lambda: refuse_unquotable_names(contract, actions),
        lambda: plugin.emit(contract, actions),
        lambda: plugin.discover_imports(contract, actions),
    ]
    for call in calls:
        refusal = _refusal_of(call)
        assert refusal.kind == REFUSAL_KIND
        assert where in str(refusal)
        assert reason in str(refusal)
        assert refusal.remediation and "double quote" in " ".join(refusal.remediation)
    if not actions:
        errors, _ = validate_snowflake_column_types(contract)
        assert any(where in line and reason in line for line in errors), errors


def test_the_refusal_kind_is_its_own_and_matches_no_tag_or_column_kind() -> None:
    assert REFUSAL_KIND == "snowflake-identifier-invalid"
    assert not REFUSAL_KIND.startswith("snowflake-tag")
    assert REFUSAL_KIND != "snowflake-name-invalid"


# ---------------------------------------------------------------------------
# refusals by name kind
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key, value, reason",
    [
        ("database", 'SHELF"DB', "double quote"),
        ("schema", "LEND\tING", "control character (U+0009)"),
        ("table", "LOANS\n", "control character (U+000A)"),
        ("table", "t" * 256, "256 characters"),
        ("database", ["SHELF_DB"], "not text"),
        ("schema", {"name": "LENDING"}, "not text"),
        ("table", True, "not text"),
    ],
)
def test_a_table_expose_with_a_bad_name_is_refused_everywhere(
    key: str, value: Any, reason: str
) -> None:
    contract = _contract(_expose(**{key: value}))
    _agree(contract, f"exposes[0].binding.location.{key}", reason)


def test_a_view_expose_with_a_bad_name_is_refused_everywhere() -> None:
    contract = _contract(_expose(format="snowflake_view", view='LOANS"V'))
    _agree(contract, "exposes[0].binding.location.view", "double quote")


def _policies(kind: str, *names: Any) -> Dict[str, Any]:
    """``security`` with one masking or row access policy for each name."""
    body = {"masking": ("body", "'***'"), "row_access": ("condition", "TRUE")}[kind]
    return {
        "policies": {
            kind: [
                {"name": name, "signature": "(VAL VARCHAR) RETURNS BOOLEAN", body[0]: body[1]}
                for name in names
            ]
        }
    }


@pytest.mark.parametrize("kind", ["masking", "row_access"])
@pytest.mark.parametrize(
    "value, reason",
    [
        ('MASK"EMAIL', "double quote"),
        ("MASK\nEMAIL", "control character (U+000A)"),
        ("MASK\u202eEMAIL", "format character"),
        ("m" * 256, "256 characters"),
        (["MASK_EMAIL"], "not text"),
    ],
)
def test_a_policy_name_that_cannot_be_quoted_is_refused_everywhere(
    kind: str, value: Any, reason: str
) -> None:
    contract = _contract(_expose(), security=_policies(kind, value))
    _agree(contract, f"security.policies.{kind}[0].name", reason)


def test_a_policy_is_named_by_its_position_and_a_good_one_before_it_passes() -> None:
    contract = _contract(_expose(), security=_policies("row_access", "BRANCH_ONLY", 'BAD"NAME'))
    _agree(contract, "security.policies.row_access[1].name", "double quote")


def test_a_policy_name_that_is_not_set_is_left_to_the_other_checks() -> None:
    contract = _contract(_expose(), security=_policies("masking", None, ""))
    assert refuse_unquotable_names(contract) is None


def test_a_policy_name_with_a_dot_a_space_or_a_dollar_is_still_taken() -> None:
    contract = _contract(_expose(), security=_policies("row_access", "branch.only", "a b$"))
    assert refuse_unquotable_names(contract) is None
    assert _plugin().discover_imports(contract)


def test_the_second_expose_is_named_by_its_position() -> None:
    contract = _contract(_expose("loans"), _expose("holds", table='HOLDS"'))
    _agree(contract, "exposes[1].binding.location.table", "double quote")


def test_the_first_bad_name_is_the_one_raised_and_validate_reports_each() -> None:
    contract = _contract(_expose(database='A"', schema="B\t"))
    assert "location.database" in str(_refusal_of(lambda: _plugin().emit(contract)))
    errors, _ = validate_snowflake_column_types(contract)
    named = [line for line in errors if "quoted Snowflake name" in line]
    assert len(named) == 2


def test_a_warehouse_the_module_creates_is_judged() -> None:
    contract = _contract(
        _expose(warehouse='SHELF"WH'), packaging={"mode": "isolated", "pool": "library-pool"}
    )
    _agree(contract, "exposes[0].binding.location.warehouse", "double quote")


def test_a_warehouse_the_module_creates_is_judged_when_the_expose_has_no_id() -> None:
    expose = _expose(warehouse='SHELF"WH')
    del expose["exposeId"]
    contract = _contract(expose, packaging={"mode": "isolated", "pool": "library-pool"})
    _agree(contract, "exposes[0].binding.location.warehouse", "double quote")


# ---------------------------------------------------------------------------
# what a placeholder, and Unicode, cannot hide
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        '{{ env.X"_PASSWORD }}',
        "T{{ env.A\x1b[2J_TOKEN }}",
        "{{ env.A\u202e }}",
        "{{ env.A\nB }}",
        "{{ env.A\x00 }}",
        '{{ env.A }}"',
        '"{{ env.A }}',
    ],
)
def test_a_placeholder_does_not_hide_a_quote_or_a_control_character(name: str) -> None:
    """The template pass leaves a placeholder that looks like a credential as written, so what
    is between its braces is part of the name."""
    assert identifier_problem(name) is not None


def test_a_placeholder_left_unfilled_cannot_carry_a_quote_into_the_module_or_an_import_id() -> None:
    from fluid_build.cli._common import resolve_env_templates_in_contract

    resolved = resolve_env_templates_in_contract(
        _contract(_expose(table='{{ env.X"_PASSWORD }}'), _expose("holds", table="HOLDS"))
    )
    _agree(resolved, "exposes[0].binding.location.table", "double quote")


@pytest.mark.parametrize(
    "char, kind",
    [
        ("\u0085", "control character"),
        ("\u2028", "line separator"),
        ("\u2029", "paragraph separator"),
        ("\u200b", "format character"),
        ("\u202e", "format character"),
        ("\ud800", "surrogate"),
    ],
)
def test_a_control_format_or_separator_character_is_refused(char: str, kind: str) -> None:
    problem = identifier_problem(f"LOA{char}NS")
    assert problem is not None and kind in problem


@pytest.mark.parametrize("name", ["café", "名前", "ÀÉÎ", "ñandú", "a\u00a0b"])
def test_ordinary_non_ascii_text_still_passes(name: str) -> None:
    assert identifier_problem(name) is None


def test_a_warehouse_the_module_does_not_create_is_not_judged_here() -> None:
    # Referenced: the module writes no warehouse (a task names it, and tasks are judged by name).
    contract = _contract(
        _expose(warehouse="SHELF\tWH"), packaging={"mode": "shared", "pool": "LIBRARY_POOL"}
    )
    assert refuse_unquotable_names(contract) is None
    assert refuse_unquotable_names(_contract(_expose(warehouse="SHELF\tWH"))) is None


@pytest.mark.parametrize("key", ["external_volume", "externalVolume"])
def test_an_external_volume_the_binding_names_is_judged(key: str) -> None:
    expose = _expose(
        format="iceberg",
        catalog="snowflake",
        warehouse="s3://shelf-archive/lending/",
        iam_role_arn=ROLE,
    )
    expose["binding"]["icebergConfig"] = {"properties": {key: 'SHELF"VOL'}}
    contract = _contract(expose)
    _agree(contract, f"exposes[0].binding.icebergConfig.properties.{key}", "double quote")


def test_an_iceberg_warehouse_url_is_not_a_name() -> None:
    expose = _expose(
        format="iceberg",
        catalog="snowflake",
        warehouse="s3://shelf-archive/lending/",
        iam_role_arn=ROLE,
    )
    assert refuse_unquotable_names(_contract(expose)) is None


_PLANNED = [
    ("sf.stream.ensure", stream_action, ("EVENTS",), "name"),
    ("sf.task.ensure", task_action, ("WH",), "name"),
    ("sf.view.ensure", planned_view_action, (), "name"),
    ("sf.procedure.ensure", procedure_action, (), "name"),
    ("sf.udf.ensure", function_action, (), "name"),
]


@pytest.mark.parametrize("op, build, extra, field", _PLANNED)
@pytest.mark.parametrize("value, reason", [('N"AME', "double quote"), ("N\x7fAME", "U+007F")])
def test_a_planned_object_with_a_bad_name_is_refused(
    op: str, build: Any, extra: Any, field: str, value: str, reason: str
) -> None:
    action = build("SHELF_DB", "LENDING", *extra)
    action["name"] = value
    contract = _contract(_expose())
    _agree(contract, f"actions[1] ({op}).name", reason, actions=[{"op": "noop"}, action])


@pytest.mark.parametrize("op, build, extra, field", _PLANNED)
@pytest.mark.parametrize("field_name", ["database", "schema"])
def test_a_planned_objects_container_name_is_judged_too(
    op: str, build: Any, extra: Any, field: str, field_name: str
) -> None:
    action = build("SHELF_DB", "LENDING", *extra)
    action[field_name] = 'X"Y'
    _agree(_contract(_expose()), f"actions[0] ({op}).{field_name}", "double quote", [action])


def test_a_planned_streams_source_table_and_a_tasks_warehouse_and_after_are_judged() -> None:
    stream = stream_action("SHELF_DB", "LENDING", 'LOANS"')
    _agree(_contract(), "actions[0] (sf.stream.ensure).source_table", "double quote", [stream])
    task = task_action("SHELF_DB", "LENDING", 'WH"')
    _agree(_contract(), "actions[0] (sf.task.ensure).warehouse", "double quote", [task])
    task = task_action("SHELF_DB", "LENDING", "WH")
    task["after"] = ["OK", 'BAD"']
    _agree(_contract(), "actions[0] (sf.task.ensure).after[1]", "double quote", [task])


def test_actions_may_be_a_generator_and_are_still_emitted() -> None:
    action = stream_action("SHELF_DB", "LENDING", "LOANS")
    resources = _plugin().emit(_contract(_expose()), (a for a in [action]))
    assert "snowflake_stream_on_table" in resources


def test_an_action_with_an_op_the_module_does_not_write_is_not_judged() -> None:
    action = {"op": "sf.sql.execute", "name": 'A"B', "database": "D", "schema": "S"}
    assert refuse_unquotable_names(_contract(_expose()), [action]) is None


def test_a_name_of_spaces_is_text_here_and_unset_to_the_binding_shape_checks() -> None:
    contract = _contract(_expose(table="   "))
    assert refuse_unquotable_names(contract) is None
    assert _refusal_of(lambda: _plugin().emit(contract)).kind == "snowflake-binding-shape"


def test_a_name_that_is_not_set_is_left_to_the_binding_shape_checks() -> None:
    contract = _contract(_expose(database=None, schema="", warehouse=None))
    assert refuse_unquotable_names(contract) is None


def test_a_contract_with_no_snowflake_expose_or_an_odd_shape_is_not_refused() -> None:
    assert refuse_unquotable_names({}) is None
    assert refuse_unquotable_names({"exposes": "x"}) is None
    assert refuse_unquotable_names({"exposes": [None, 3, {"binding": 4}]}) is None
    other = {"exposeId": "x", "binding": {"platform": "aws", "location": {"table": 'A"'}}}
    assert refuse_unquotable_names({"exposes": [other]}) is None


def test_nothing_is_written_when_a_name_is_refused() -> None:
    contract = _contract(_expose(), _expose("holds", table='HOLDS"'))
    resources: Dict[str, Any] = {}
    with pytest.raises(UnsupportedBindingError):
        resources.update(_plugin().emit(contract))
    assert resources == {}


# ---------------------------------------------------------------------------
# a legal name comes out as it went in
# ---------------------------------------------------------------------------

_AWKWARD = ["ab.cd", "x y", "a$b", "{{ env.DB }}_x", "${x}", "%{y}", "a\\b", "café"]


def _escaped(text: str) -> str:
    """OpenTofu's literal escape, as ``render_tofu_json`` writes it."""
    return text.replace("${", "$${").replace("%{", "%%{")


def _fixture_contract() -> Dict[str, Any]:
    return _contract(
        _expose("loans", warehouse="SHELF_WH"),
        _expose("loans_v", format="snowflake_view", schema="VIEWS"),
        packaging={"mode": "isolated", "pool": "library-pool"},
    )


def _fixture_actions() -> List[Dict[str, Any]]:
    return [
        stream_action("SHELF_DB", "LENDING", "LOANS"),
        task_action("SHELF_DB", "LENDING", "SHELF_WH"),
        planned_view_action("SHELF_DB", "LENDING"),
        procedure_action("SHELF_DB", "LENDING"),
        function_action("SHELF_DB", "LENDING"),
    ]


def test_a_contract_of_legal_names_emits_what_it_did_before_the_check(monkeypatch) -> None:
    contract, actions = _fixture_contract(), _fixture_actions()
    plugin = _plugin()
    with_check = plugin.emit(copy.deepcopy(contract), copy.deepcopy(actions))
    imports_with = [(b.to, b.id) for b in plugin.discover_imports(contract, actions)]
    monkeypatch.setattr(
        snowflake_identifiers, "refuse_unquotable_names", lambda *args, **kwargs: None
    )
    without = plugin.emit(copy.deepcopy(contract), copy.deepcopy(actions))
    imports_without = [(b.to, b.id) for b in plugin.discover_imports(contract, actions)]
    assert with_check == without
    assert imports_with == imports_without
    assert {"snowflake_warehouse", "snowflake_task", "snowflake_stream_on_table"} <= set(with_check)
    assert validate_snowflake_column_types(contract)[0] == []


@pytest.mark.parametrize("name", _AWKWARD)
def test_an_awkward_but_legal_name_is_not_refused_and_is_written_as_it_stands(name: str) -> None:
    contract = _contract(
        _expose(database=name, schema=name, table=name, warehouse=name),
        packaging={"mode": "isolated", "pool": "library-pool"},
    )
    assert identifier_findings_of(contract) == []
    plugin = _plugin()
    resources = plugin.emit(contract)
    (database,) = resources["snowflake_database"].values()
    (schema,) = resources["snowflake_schema"].values()
    (table,) = resources["snowflake_table"].values()
    (warehouse,) = resources["snowflake_warehouse"].values()
    assert database["name"] == schema["name"] == table["name"] == warehouse["name"] == name

    quoted = f'"{name}"."{name}"."{name}"'
    ids = {block.to.split(".")[0]: block.id for block in plugin.discover_imports(contract)}
    assert ids["snowflake_database"] == name
    assert ids["snowflake_table"] == quoted
    assert ids["snowflake_schema"] == f'"{name}"."{name}"'


@pytest.mark.parametrize("name", _AWKWARD)
def test_an_awkward_name_reaches_opentofu_as_its_literal_text(name: str) -> None:
    contract = _contract(
        _expose(database=name, schema=name, table=name, warehouse=name),
        packaging={"mode": "isolated", "pool": "library-pool"},
    )
    plugin = _plugin()
    text = build_module(plugin, contract, imports=plugin.discover_imports(contract))
    document = json.loads(text)
    resource = document["resource"]
    expected = _escaped(name)
    (table,) = resource["snowflake_table"].values()
    assert table["name"] == expected
    (database,) = resource["snowflake_database"].values()
    assert database["name"] == expected
    (warehouse,) = resource["snowflake_warehouse"].values()
    assert warehouse["name"] == expected
    imports = {entry["to"].split(".")[0]: entry["id"] for entry in document["import"]}
    assert imports["snowflake_table"] == _escaped(f'"{name}"."{name}"."{name}"')
    assert imports["snowflake_database"] == expected
    # The only text a template could read is the one the escape neutralised.
    if "${" in name or "%{" in name:
        assert "${" not in text.replace("$${", "").replace("${snowflake_", "")


def test_a_planned_objects_awkward_name_is_written_as_text_not_as_a_template() -> None:
    name = "S$" + "{path.cwd}"
    action = stream_action("SHELF_DB", "LENDING", "LOANS", name=name)
    text = build_module(_plugin(), _contract(_expose()), actions=[action])
    (stream,) = json.loads(text)["resource"]["snowflake_stream_on_table"].values()
    assert stream["name"] == _escaped(name)
    assert render_tofu_json({"x": name}).count("$${") == 1


def identifier_findings_of(contract: Dict[str, Any]) -> List[UnsupportedBindingError]:
    return snowflake_identifiers.identifier_findings(contract)


# ---------------------------------------------------------------------------
# the lower-case notice
# ---------------------------------------------------------------------------


def _notices(contract: Dict[str, Any]) -> List[str]:
    return lower_case_name_notices(contract)


def test_an_upper_case_contract_has_no_notice() -> None:
    assert _notices(_fixture_contract()) == []
    assert _plugin().plan_notices(_contract(_expose())) == []


@pytest.mark.parametrize("key", ["table", "schema", "database"])
def test_a_lower_case_name_gets_one_line_with_its_reason(key: str) -> None:
    notices = _notices(_contract(_expose(**{key: "gym_" + key})))
    (line,) = notices
    assert f"the {key} name is a different object" in line
    assert f"gym_{key}" not in line
    assert "lower-case letters" in line
    assert "dbt build" in line and "upper-case" in line
    assert "expose loans" in line


def test_a_lower_case_view_is_named_as_a_view() -> None:
    (line,) = _notices(_contract(_expose(format="snowflake_view", view="garden_v")))
    assert "the view name is a different object" in line
    assert "garden_v" not in line


def test_each_lower_case_name_of_an_expose_has_its_own_line() -> None:
    notices = _notices(_contract(_expose(database="gym", schema="members", table="visits")))
    assert [
        kind for kind in ("database", "schema", "table") if any(kind in n for n in notices)
    ] == [
        "database",
        "schema",
        "table",
    ]
    assert len(notices) == 3


def test_a_name_with_other_characters_says_so() -> None:
    (line,) = _notices(_contract(_expose(table="GYM VISITS")))
    assert "characters other than A-Z" in line


def test_a_placeholder_then_lower_case_text_gets_a_notice() -> None:
    (line,) = _notices(_contract(_expose(database="{{ env.GYM }}_db")))
    assert "the database name is" in line and "lower-case" in line
    assert "GYM" not in line


def test_a_name_of_a_placeholder_only_gets_none() -> None:
    assert _notices(_contract(_expose(database="{{ env.GYM_DB }}", table="{{ env.T }}"))) == []


def test_a_referenced_container_gets_no_notice_but_its_table_does() -> None:
    contract = _contract(
        _expose(database="library_pool", schema="shared_schema", table="loans"),
        packaging={"mode": "shared", "pool": "library_pool"},
    )
    (line,) = _notices(contract)
    assert "the table name is" in line


def test_a_referenced_container_gets_no_notice_when_the_expose_has_no_id() -> None:
    expose = _expose(database="library_pool", schema="shared_schema", table="LOANS")
    del expose["exposeId"]
    contract = _contract(expose, packaging={"mode": "shared", "pool": "library_pool"})
    assert _notices(contract) == []


def test_a_view_the_module_does_not_create_gets_no_notice() -> None:
    expose = _expose(format="snowflake_view", view="garden_v")
    del expose["binding"]["location"]["query"]
    assert _notices(_contract(expose)) == []


def test_the_notice_does_not_claim_an_unquoted_client_reads_a_name_it_cannot_write() -> None:
    (line,) = _notices(_contract(_expose(table="GYM-VISITS")))
    assert "or none when the name cannot be written unquoted" in line


def test_a_name_that_cannot_be_quoted_is_refused_not_noted() -> None:
    assert _notices(_contract(_expose(table='gym"visits'))) == []


def test_a_contract_that_is_not_the_shape_gets_no_notice_and_no_error() -> None:
    assert _notices({}) == []
    assert _notices({"exposes": [None, {"binding": "x"}]}) == []
    assert _notices(_contract(_expose(table=5, schema=["a"]))) == []
    assert _notices(_contract(_expose(), packaging="oops")) == []


def test_the_notice_is_surfaced_by_the_plan_next_to_the_tag_notices() -> None:
    contract = _contract(_expose(table="visits"))
    lines = _plugin().plan_notices(contract)
    assert any("the table name is" in line for line in lines)


def test_the_notice_is_never_a_validation_error_or_a_refusal() -> None:
    contract = _contract(_expose(database="gym", schema="members", table="visits"))
    assert validate_snowflake_column_types(contract)[0] == []
    _plugin().emit(contract)
    assert [b.id for b in _plugin().discover_imports(contract)][:1] == ["gym"]
