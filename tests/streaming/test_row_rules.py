# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Column rules a managed Flink job enforces on each row, and the dead letter that takes the rest."""

import copy

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.streaming.compiler import compile_contract, validation_errors, validation_notes
from fluid_build.streaming.rules import rule_findings

TOPIC = "orders-rejected"


def column(contract, name):
    return next(c for c in contract["exposes"][0]["contract"]["schema"] if c["name"] == name)


def add_column(contract, name, type_):
    """A scalar column on the output and on the stream, read by name."""
    contract["exposes"][0]["contract"]["schema"].append({"name": name, "type": type_})
    contract["builds"][0]["properties"]["stream"]["schema"].append({"name": name, "type": type_})


def routed(contract, topic=TOPIC):
    contract["builds"][0]["properties"]["stream"]["deadLetter"] = {"sink": "topic", "topic": topic}
    return contract


def library(metric, severity="error", **extra):
    return {"type": "library", "metric": metric, "severity": severity, "name": metric, **extra}


def statements(contract):
    (artifact,) = compile_contract(contract)
    return artifact.statements


def inserts(contract):
    *_, good, dead = statements(contract)
    return good, dead


# -- what compiles, shape by shape --------------------------------------------------------


def test_an_enum_rule_is_a_where_on_the_table_and_its_complement_on_the_dead_letter(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    good, dead = inserts(routed(contract))
    where = "((`event_id` IS NULL) OR COALESCE((`event_id` IN ('a', 'b')), FALSE))"
    assert good.endswith(f"FROM `forge_rows`\nWHERE {where}")
    assert dead.endswith(f"FROM `forge_rows`\nWHERE NOT ({where})")
    assert "CASE WHEN NOT (" + where + ") THEN 'event_id.enum' END" in dead


def test_a_value_with_a_quote_is_escaped(contract):
    column(contract, "event_id")["quality"] = [
        library("invalidValues", arguments={"validValues": ["it's", "b'; DROP TABLE t; --"]})
    ]
    good, _ = inserts(routed(contract))
    assert "('it''s', 'b''; DROP TABLE t; --')" in good and "it's" not in good.replace("it''s", "")


def test_a_range_is_a_between_and_a_null_value_passes_it(contract):
    add_column(contract, "copies", "int")
    column(contract, "copies")["validationRules"] = [
        {"type": "range", "constraint": "between 0 and 100"}
    ]
    good, _ = inserts(routed(contract))
    assert "((`copies` IS NULL) OR COALESCE((`copies` BETWEEN 0 AND 100), FALSE))" in good


@pytest.mark.parametrize(
    ("constraint", "sql"),
    [
        (">= 0", "COALESCE((`fine` >= 0), FALSE)"),
        (
            "> -1.5 and < 2.25",
            "(COALESCE((`fine` > (-1.5)), FALSE) AND COALESCE((`fine` < 2.25), FALSE))",
        ),
        (">= 0 and <= 9.5", "COALESCE((`fine` BETWEEN 0 AND 9.5), FALSE)"),
    ],
)
def test_a_range_of_other_shapes_is_exact_decimal_text(contract, constraint, sql):
    add_column(contract, "fine", "decimal(8,2)")
    column(contract, "fine")["validationRules"] = [{"type": "range", "constraint": constraint}]
    good, _ = inserts(routed(contract))
    assert f"(`fine` IS NULL) OR {sql}" in good


def test_a_regex_rule_is_a_search_anywhere_match(contract):
    column(contract, "event_id")["validationRules"] = [
        {"type": "regex", "constraint": r"^evt-\d+$"}
    ]
    good, _ = inserts(routed(contract))
    assert r"COALESCE(REGEXP(`event_id`, '^evt-\d+$'), FALSE)" in good


def test_a_library_pattern_and_valid_values_must_both_hold(contract):
    column(contract, "event_id")["quality"] = [
        library("invalidValues", arguments={"validValues": ["a1", "b2"], "pattern": "^[a-z]\\d$"})
    ]
    good, _ = inserts(routed(contract))
    assert (
        "IN ('a1', 'b2')" in good and "REGEXP(`event_id`, '^[a-z]\\d$')" in good and " AND " in good
    )


def test_missing_values_and_null_values_are_row_checks(contract):
    add_column(contract, "shelf", "string")
    column(contract, "event_id")["quality"] = [
        library("nullValues", mustBe=0),
        library("missingValues", arguments={"missingValues": [None, "", "n/a"]}, mustBe=0),
    ]
    column(contract, "shelf")["quality"] = [
        library("missingValues", arguments={"missingValues": ["", "-"]}),
    ]
    good, _ = inserts(routed(contract))
    assert "(`event_id` IS NOT NULL)" in good
    assert (
        "((`event_id` IS NOT NULL) AND NOT (COALESCE((`event_id` IN ('', 'n/a')), FALSE)))" in good
    )
    # No NULL among the values listed as missing: a NULL is not one of them.
    assert "((`shelf` IS NULL) OR NOT (COALESCE((`shelf` IN ('', '-')), FALSE)))" in good


def test_a_dq_valid_values_rule_and_a_simplified_expression_compile(contract):
    spec = contract["exposes"][0]["contract"]
    add_column(contract, "shelf", "string")
    spec["dq"] = {
        "rules": [
            {
                "id": "shelf-known",
                "type": "valid_values",
                "selector": "shelf",
                "severity": "error",
                "validValues": ["north", "south"],
            }
        ]
    }
    spec["quality"] = [
        {"rule": "id-present", "expression": "event_id <> ''", "severity": "error"},
    ]
    good, dead = inserts(routed(contract))
    assert "((`shelf` IS NULL) OR COALESCE((`shelf` IN ('north', 'south')), FALSE))" in good
    assert "COALESCE((`event_id` <> ''), FALSE)" in good
    assert "THEN 'shelf-known' END" in dead and "THEN 'id-present' END" in dead


NEW, OLD = "0.8.0-preview.1", "0.7.7"

#: A ``valid_values`` rule whose description reads like a list of values before FLUID 0.8.0.
SHELF_RULE = {
    "id": "shelf-known",
    "type": "valid_values",
    "selector": "shelf",
    "severity": "error",
    "description": "Only valid values: the states a door can have",
}


def shelf_check(version, type_="string", *rules, **more):
    """The row check of :data:`SHELF_RULE` over a ``shelf`` column, as SQL."""
    from fluid_build.streaming import flink_sql
    from fluid_build.streaming.rules import _dq_predicate
    from fluid_build.streaming.types import parse_fields

    model = flink_sql.column_model(parse_fields([{"name": "shelf", "type": "string"}]))
    shelf = {"name": "shelf", "type": type_, "validationRules": list(rules), **more}
    return flink_sql.print_predicate(_dq_predicate(SHELF_RULE, model, [shelf], version), model)


@pytest.mark.parametrize(
    ("version", "listed", "unlisted"),
    [(NEW, "('open', 'shut')", "the states"), (OLD, "('the states a door can have')", "'open'")],
)
def test_a_rules_description_lists_values_only_before_0_8(contract, version, listed, unlisted):
    contract["fluidVersion"] = version
    add_column(contract, "shelf", "string")
    column(contract, "shelf")["validationRules"] = [{"type": "enum", "constraint": "open,shut"}]
    contract["exposes"][0]["contract"]["dq"] = {"rules": [SHELF_RULE]}
    good, _ = inserts(routed(contract))
    assert f"`shelf` IN {listed}" in good
    if version == NEW:
        assert unlisted not in good


def test_an_enum_type_beside_a_regex_holds_both_from_0_8():
    check = shelf_check(NEW, "enum('open','shut')", {"type": "regex", "constraint": "^[a-z]+$"})
    assert "`shelf` IN ('open', 'shut')" in check and "^[a-z]+$" in check


@pytest.mark.parametrize(("version", "listed"), [(NEW, "('A|B', 'C')"), (OLD, "('A', 'B', 'C')")])
def test_an_enum_list_is_split_at_commas_only_from_0_8(contract, version, listed):
    contract["fluidVersion"] = version
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "A|B,C"}]
    good, _ = inserts(routed(contract))
    assert f"`event_id` IN {listed}" in good


@pytest.mark.parametrize(
    ("more", "why"),
    [
        ({"labels": {"references": "gold.library.shelves.code"}}, "cannot look up"),
        ({"validationRules": [{"type": "custom", "constraint": "short"}]}, "cannot read"),
        ({}, "does not say what is allowed"),
    ],
)
def test_a_rule_the_job_cannot_say_on_one_row_is_refused_from_0_8(contract, more, why):
    contract["fluidVersion"] = NEW
    add_column(contract, "shelf", "string")
    column(contract, "shelf").update(more)
    contract["exposes"][0]["contract"]["dq"] = {"rules": [SHELF_RULE]}
    with pytest.raises(ValueError, match=f"shelf-known.*{why}"):
        compile_contract(routed(contract))


def test_a_custom_constraint_is_a_whole_predicate_and_two_valued(contract):
    add_column(contract, "copies", "int")
    column(contract, "event_id")["validationRules"] = [
        {"type": "custom", "constraint": "copies > 0 AND event_id IS NOT NULL"}
    ]
    good, _ = inserts(routed(contract))
    assert "(COALESCE((`copies` > 0), FALSE) AND (`event_id` IS NOT NULL))" in good


def test_required_stays_a_not_null_column_with_no_extra_where(contract):
    column(contract, "event_id")["quality"] = [
        library("invalidValues", arguments={"validValues": ["a"]})
    ]
    sql = "\n".join(statements(routed(contract)))
    assert "`event_id` STRING NOT NULL" in sql
    assert "WHERE" in sql and "`event_id` IS NOT NULL" not in sql.split("WHERE", 1)[1]


# -- a row lands in exactly one place ----------------------------------------------------


def test_a_row_whose_predicate_is_null_goes_to_the_dead_letter(contract):
    """FLUID SQL/1 is two-valued: a NULL operand is FALSE, so the row fails, never vanishes."""
    column(contract, "event_id")["validationRules"] = [
        {"type": "custom", "constraint": "event_id = 'abc'"}
    ]
    good, dead = inserts(routed(contract))
    where = "COALESCE((`event_id` = 'abc'), FALSE)"
    assert good.endswith(f"WHERE {where}") and dead.endswith(f"WHERE NOT ({where})")
    tree = fs.parse("event_id = 'abc'")
    for row, passes in (
        ({"event_id": None}, False),
        ({"event_id": "abc"}, True),
        ({"event_id": "x"}, False),
    ):
        assert fs.evaluate(tree, row, predicate=True) is passes  # the oracle for the SQL above


def test_the_two_where_clauses_are_exact_complements_for_several_rules(contract):
    add_column(contract, "copies", "int")
    column(contract, "event_id")["quality"] = [
        library("invalidValues", arguments={"validValues": ["a"]})
    ]
    column(contract, "copies")["validationRules"] = [{"type": "range", "constraint": ">= 0"}]
    good, dead = inserts(routed(contract))
    passes = good.split("WHERE ", 1)[1]
    assert dead.split("WHERE ", 1)[1] == f"NOT ({passes})"
    assert dead.count("CASE WHEN NOT (") == 2 and "CONCAT_WS(','" in dead


def test_the_dead_letter_carries_rule_ids_source_position_and_the_row(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    statements_ = statements(routed(contract))
    ddl = next(s for s in statements_ if s.startswith("CREATE TEMPORARY TABLE `forge_dead_letter`"))
    assert "`rule_ids` STRING" in ddl and "`source_offset` BIGINT" in ddl
    assert "`record` ROW<`event_id` STRING," in ddl  # a required column is nullable in the record
    assert (
        "'topic' = 'orders-rejected'" in ddl
        and "'properties.bootstrap.servers' = 'kafka:9092'" in ddl
    )
    view = next(s for s in statements_ if s.startswith("CREATE TEMPORARY VIEW"))
    assert "`src`.`__offset` AS `__offset`" in view
    source = next(s for s in statements_ if s.startswith("CREATE TEMPORARY TABLE `source_events`"))
    assert "`__offset` BIGINT NOT NULL METADATA FROM 'offset' VIRTUAL" in source
    _, dead = inserts(contract)
    assert "`__topic`, `__partition`, `__offset`," in dead and "CAST(ROW(`event_id`" in dead


def test_the_operator_runs_both_inserts_as_one_set_and_the_session_as_one_statement(contract):
    from tests.streaming.test_session_target import to_session

    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    routed(contract)
    (operator,) = compile_contract(copy.deepcopy(contract))
    properties = operator.resources[0]["data"]["job.properties"]
    assert properties.startswith(f"count={len(operator.statements)}\ninserts=2\n")
    (session,) = compile_contract(to_session(contract))
    *_, last = session.statements
    assert last.startswith("EXECUTE STATEMENT SET\nBEGIN\nINSERT INTO `lake`.`commerce`.`orders`")
    assert last.endswith(";\nEND") and last.count("INSERT INTO") == 2
    assert len(session.statements) == len(operator.statements) - 1  # the two INSERTs are one


# -- the digest -----------------------------------------------------------------------


def test_a_build_that_compiles_no_rule_keeps_its_bytes_and_its_digest(contract):
    (base,) = compile_contract(copy.deepcopy(contract))
    assert base.digest.startswith("2760a077")
    assert "inserts=" not in base.resources[0]["data"]["job.properties"]
    assert base.dead_letter_topic is None
    # A dead letter with nothing to send, or only rules that never drop a row, changes nothing.
    declared = routed(copy.deepcopy(contract))
    (unused,) = compile_contract(declared)
    assert unused.digest == base.digest and unused.statements == base.statements
    column(declared, "event_id")["quality"] = [
        library("invalidValues", "warn", arguments={"validValues": ["a"]})
    ]
    (advisory,) = compile_contract(declared)
    assert advisory.digest == base.digest
    assert advisory.resources[0]["data"] == base.resources[0]["data"]


def test_a_rule_that_compiles_changes_the_digest_and_the_statement_pin_is_stable(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    (first,) = compile_contract(routed(copy.deepcopy(contract)))
    (again,) = compile_contract(routed(copy.deepcopy(contract)))
    assert first.digest == again.digest and not first.digest.startswith("2760a077")
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b|c"}]
    (changed,) = compile_contract(routed(contract))
    assert changed.digest != first.digest
    assert first.dead_letter_topic == TOPIC


def test_a_rule_that_compiles_leaves_the_not_enforced_reports(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    routed(contract)
    column(contract, "event_id")["quality"] = [
        library("invalidValues", "warn", arguments={"validValues": ["a"]})
    ]
    assert validation_errors(contract) == []
    notes = validation_notes(contract)
    assert len(notes) == 1 and "invalidValues" in notes[0]  # the warn rule only
    assert [f["rule"] for f in rule_findings(contract)["ingest-orders"]] == ["invalidValues"]


# -- what is refused, and why --------------------------------------------------------------


def test_an_error_rule_that_compiles_still_needs_a_dead_letter(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    with pytest.raises(ValueError) as refused:
        compile_contract(contract)
    message = str(refused.value)
    assert (
        "nowhere to send" in message and "properties.stream.deadLetter with sink: topic" in message
    )
    assert "warn severity" in message and "batch build" in message


@pytest.mark.parametrize(
    "dead",
    [
        {"enabled": False, "sink": "topic", "topic": TOPIC},
        None,
    ],
)
def test_a_disabled_or_absent_dead_letter_is_no_dead_letter(contract, dead):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    if dead:
        contract["builds"][0]["properties"]["stream"]["deadLetter"] = dead
    with pytest.raises(ValueError, match="nowhere to send"):
        compile_contract(contract)


def test_a_regex_outside_the_subset_is_refused_at_error_and_not_enforced_at_warn(contract):
    rule = {"type": "regex", "constraint": "(?=evt)"}
    column(contract, "event_id")["validationRules"] = [rule]
    with pytest.raises(ValueError, match=r"group option.*warn severity"):
        compile_contract(routed(contract))
    column(contract, "event_id")["validationRules"] = []
    column(contract, "event_id")["quality"] = [
        library("invalidValues", "warn", arguments={"pattern": "(?=evt)"})
    ]
    (artifact,) = compile_contract(contract)
    assert artifact.dead_letter_topic is None and validation_notes(contract)


def test_a_function_outside_the_subset_is_refused_at_error_and_not_enforced_at_warn(contract):
    expression = "COALESCE(event_id, 'x') = 'x'"
    spec = contract["exposes"][0]["contract"]
    spec["quality"] = [{"rule": "no-coalesce", "expression": expression, "severity": "error"}]
    with pytest.raises(ValueError, match=r"no-coalesce.*Coalesce is outside the subset"):
        compile_contract(routed(contract))
    spec["quality"][0]["severity"] = "warning"
    (artifact,) = compile_contract(contract)
    assert artifact.dead_letter_topic is None
    assert any("no-coalesce" in note for note in validation_notes(contract))


def test_an_unknown_shape_is_refused_naming_its_keys(contract):
    column(contract, "event_id")["quality"] = [
        {"rule": "accepted_values", "values": ["a"], "severity": "error"}
    ]
    with pytest.raises(ValueError) as refused:
        compile_contract(routed(contract))
    message = str(refused.value)
    assert "'accepted_values'" in message and "['rule', 'severity', 'values']" in message


@pytest.mark.parametrize(
    ("item", "why"),
    [
        (library("duplicateValues", mustBe=0), "many rows"),
        (library("invalidValues", mustBe=5, arguments={"validValues": ["a"]}), "not zero"),
        (library("invalidValues", mustBeLessThan=10, arguments={"validValues": ["a"]}), "not zero"),
        (library("invalidValues", arguments={"validValues": ["a"], "other": 1}), "'other'"),
        (library("invalidValues", arguments={}), "neither validValues nor a pattern"),
        (library("invalidValues", arguments={"validValues": [True]}), "text or a number"),
        (library("missingValues", arguments={"missingValues": [None], "x": 1}), "one list"),
        ({"type": "sql", "query": "SELECT 1", "severity": "error"}, "a library metric"),
        ({"type": "text", "description": "d", "severity": "error"}, "a library metric"),
    ],
)
def test_a_library_rule_with_no_meaning_for_one_row_is_refused(contract, item, why):
    column(contract, "event_id")["quality"] = [item]
    with pytest.raises(ValueError, match=why):
        compile_contract(routed(contract))


@pytest.mark.parametrize(
    ("rule", "why"),
    [
        ({"type": "range", "constraint": "positive"}, "range is not"),
        ({"type": "enum", "constraint": ""}, "constraint"),
        ({"type": "enum", "constraint": ","}, "lists no values"),
        ({"type": "custom", "constraint": "event_id ="}, "not a FLUID SQL/1 predicate"),
        ({"type": "custom", "constraint": "other = 1"}, "not a FLUID SQL/1 predicate"),
    ],
)
def test_a_validation_rule_that_does_not_read_is_refused(contract, rule, why):
    column(contract, "event_id")["validationRules"] = [rule]
    with pytest.raises(ValueError, match=why):
        compile_contract(routed(contract))


def test_a_rule_on_a_nested_field_or_a_stream_column_is_not_a_row_check_of_the_output(contract):
    column(contract, "customer")["fields"][0]["quality"] = [
        library("invalidValues", arguments={"validValues": ["a"]})
    ]
    with pytest.raises(ValueError, match="nested type"):
        compile_contract(routed(contract))
    column(contract, "customer")["fields"][0].pop("quality")
    contract["builds"][0]["properties"]["stream"]["schema"][0]["quality"] = [
        library("invalidValues", arguments={"validValues": ["a"]})
    ]
    with pytest.raises(ValueError, match="stream column"):
        compile_contract(routed(contract))


def test_a_float_column_has_no_exact_value_so_its_rule_is_refused(contract):
    add_column(contract, "ratio", "double")
    column(contract, "ratio")["validationRules"] = [{"type": "range", "constraint": ">= 0"}]
    with pytest.raises(ValueError, match="no FLUID SQL/1 type"):
        compile_contract(routed(contract))


def test_a_build_with_its_own_sql_cannot_route_rows(contract):
    props = contract["builds"][0]["properties"]
    props["sql"] = "SELECT event_id, customer, items, attributes, event_time FROM source_events"
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    with pytest.raises(ValueError, match="properties.sql is the contract's own query"):
        compile_contract(routed(contract))


@pytest.mark.parametrize("name", ["__topic", "__PARTITION", "__offset"])
def test_a_column_named_like_the_record_position_is_refused_when_rules_compile(contract, name):
    add_column(contract, name, "string")
    assert compile_contract(copy.deepcopy(contract))  # no rule: the name is free
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    with pytest.raises(ValueError, match=f"rename the column {name}"):
        compile_contract(routed(contract))


@pytest.mark.parametrize(
    ("spec", "key", "why"),
    [
        ({"sink": "table"}, "sink", "topic only"),
        ({"topic": TOPIC}, "sink", "sink: table, the default"),
        (
            {"sink": "topic", "topic": TOPIC, "maxRecordsBeforeAbort": 0},
            "maxRecordsBeforeAbort",
            "does not count",
        ),
        (
            {"sink": "topic", "topic": TOPIC, "alertOn": ["schema_violation"]},
            "alertOn",
            "no dead-letter alert",
        ),
        ({"sink": "topic", "topic": TOPIC, "table": "t"}, "table", "only sink: topic"),
        ({"sink": "topic"}, "topic", "requires the dead-letter topic"),
        ({"sink": "topic", "topic": "a b"}, "topic", "requires the dead-letter topic"),
        ({"sink": "topic", "topic": TOPIC, "extra": 1}, "", "unsupported field"),
        ({"sink": "topic", "topic": TOPIC, "enabled": "yes"}, "enabled", "true or false"),
    ],
)
def test_a_dead_letter_key_managed_flink_does_not_honour_is_refused_with_the_reason(
    contract, spec, key, why
):
    contract["builds"][0]["properties"]["stream"]["deadLetter"] = spec
    with pytest.raises(ValueError, match=why) as refused:
        compile_contract(contract)
    assert f"properties.stream.deadLetter{'.' + key if key else ''}" in str(refused.value)
    assert validation_errors(contract)  # validate reports it too


@pytest.mark.parametrize(
    ("mark", "where"),
    [
        ({"sensitivity": "pii"}, "event_id (sensitivity: pii)"),
        ({"tags": ["pii-email"]}, "event_id (tag pii-email)"),
        ({"tags": ["confidential"]}, "event_id (tag confidential)"),
        ({"tags": ["PII"]}, "event_id (tag PII)"),
        ({"tags": [" Personal-Data "]}, "event_id (tag  Personal-Data )"),
        ({"tags": ["PHI"]}, "event_id (tag PHI)"),
        ({"tags": ["sensitive"]}, "event_id (tag sensitive)"),
        ({"tags": ["Pii-Email"]}, "event_id (tag Pii-Email)"),
    ],
)
def test_a_dead_letter_on_a_sensitive_column_is_refused(contract, mark, where):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    column(contract, "event_id").update(mark)
    with pytest.raises(ValueError, match="in the clear") as refused:
        compile_contract(routed(contract))
    assert where in str(refused.value)


def test_a_sensitive_column_on_the_stream_or_inside_a_struct_is_found_too(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    column(contract, "customer")["fields"][0]["sensitivity"] = "restricted"
    with pytest.raises(ValueError, match=r"customer\.fields"):
        compile_contract(routed(contract))
    column(contract, "customer")["fields"][0].pop("sensitivity")
    contract["builds"][0]["properties"]["stream"]["schema"][0]["sensitivity"] = "phi"
    with pytest.raises(ValueError, match="the stream"):
        compile_contract(routed(contract))
    # A column marked "none", or a dead letter nobody sends rows to, is not refused.
    contract["builds"][0]["properties"]["stream"]["schema"][0]["sensitivity"] = "none"
    assert compile_contract(routed(contract))


def test_a_policy_is_still_refused_whatever_the_dead_letter_says(contract):
    column(contract, "event_id")["policy"] = {"privacy": {}}
    with pytest.raises(ValueError, match=r"\.policy is a policy"):
        compile_contract(routed(contract))


def test_the_node_types_a_rule_is_built_from_are_fluid_sql_nodes(contract):
    """The tree a rule compiles to is checked by FLUID SQL/1's own checker, not by this lane."""
    from fluid_build.streaming.rules import declared_by, plan_rules

    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a|b"}]
    expose = contract["exposes"][0]
    declared = declared_by(
        expose, 0, contract["builds"][0]["properties"]["stream"], "ingest-orders"
    )
    (artifact,) = compile_contract(routed(copy.deepcopy(contract)))
    plan = plan_rules(declared, artifact.target_fields, expose["contract"]["schema"])
    (compiled,) = plan.compiled
    assert isinstance(compiled.predicate, n.Or) and not plan.refused


@pytest.mark.parametrize("target", ["operator", "session"])
def test_only_a_build_that_checks_rules_names_the_newer_artifact_version(
    contract, monkeypatch, target
):
    """The digest of a build with rules says which runner reads it; every other build's does not."""
    import hashlib

    from fluid_build.streaming import compiler
    from tests.streaming.test_session_target import to_session

    seen = []

    class Spy:
        @staticmethod
        def sha256(data):
            seen.append(data.decode())
            return hashlib.sha256(data)

    monkeypatch.setattr(compiler, "hashlib", Spy)
    plain = to_session(copy.deepcopy(contract)) if target == "session" else copy.deepcopy(contract)
    compile_contract(plain)
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    checked = to_session(routed(contract)) if target == "session" else routed(contract)
    compile_contract(checked)
    old, new = (
        ("flink-session-v1", "flink-session-v2")
        if target == "session"
        else (
            "flink-iceberg-v2",
            "flink-iceberg-v3",
        )
    )
    assert f'"artifactVersion":"{old}"' in seen[0] and '"rules"' not in seen[0]
    assert f'"artifactVersion":"{new}"' in seen[1] and '"rules":[{"id":"event_id.enum"' in seen[1]


def test_generate_flink_names_a_statement_set_an_insert_file(contract, tmp_path):
    import logging

    from fluid_build.cli import build_parser
    from tests.streaming.test_session_target import to_session

    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    source = tmp_path / "contract.fluid.yaml"
    import yaml

    source.write_text(yaml.safe_dump(to_session(routed(contract))))
    out = tmp_path / "out"
    args = build_parser().parse_args(["generate", "flink", str(source), "--out", str(out)])
    assert args.func(args, logging.getLogger("test")) == 0
    files = sorted(p.name for p in (out / "session" / "ingest-orders").iterdir())
    assert files[-2:] == ["06-insert.sql", "submit.sql"] and "05-setup.sql" in files
    submitted = (out / "session" / "ingest-orders" / "submit.sql").read_text()
    assert submitted.rstrip().endswith("END;") and "EXECUTE STATEMENT SET" in submitted


def test_the_examples_bytes_are_what_they_were_before_rules_existed(contract):
    """The digest, the statements and ``job.properties`` of a build with no rule, pinned.

    The values were read from the compiler as it was before a rule could compile; a change
    here rolls every deployed job that declares no rule.
    """
    import hashlib

    from tests.streaming.test_session_target import to_session

    (operator,) = compile_contract(copy.deepcopy(contract))
    assert (
        operator.digest
        == "2760a0773de8c4efe5fa50cfad792eaf77fcfae74586947187d84a038a346eed"  # pragma: allowlist secret
    )  # pragma: allowlist secret
    assert hashlib.sha256("\n".join(operator.statements).encode()).hexdigest() == (
        "68d61cde94f7d186ec3aacdccca17953c86f5738918e5e71867dd25bdc9442ad"  # pragma: allowlist secret
    )
    properties = operator.resources[0]["data"]["job.properties"]
    assert hashlib.sha256(properties.encode()).hexdigest() == (
        "1a0cb7fe38b44f04665778c8c6d074b45ea1544d380f9ad5853d1bf8eeeb7927"  # pragma: allowlist secret
    )
    (session,) = compile_contract(to_session(copy.deepcopy(contract)))
    assert (
        session.digest
        == "9498a9db4da09c10a83e33d55098cccc19da36cbe2393bd03a2dced3ceee58ae"  # pragma: allowlist secret
    )  # pragma: allowlist secret


def test_a_rule_id_with_a_comma_is_refused_because_the_dead_letter_lists_ids_by_comma(contract):
    column(contract, "event_id")["quality"] = [
        {**library("invalidValues", "error", arguments={"validValues": ["a"]}), "id": "a,b"}
    ]
    with pytest.raises(ValueError, match="its id holds a comma"):
        compile_contract(routed(contract))


def test_a_failing_row_names_the_column_whose_rule_it_failed(contract):
    add_column(contract, "amount", "int")
    add_column(contract, "score", "int")
    column(contract, "amount")["validationRules"] = [{"type": "range", "constraint": ">= 0"}]
    column(contract, "score")["validationRules"] = [{"type": "range", "constraint": ">= 0"}]
    dead = inserts(routed(contract))[1]
    assert "THEN 'amount.range' END" in dead and "THEN 'score.range' END" in dead


def test_two_rules_a_failing_row_could_not_tell_apart_are_refused(contract):
    column(contract, "event_id")["quality"] = [
        {**library("invalidValues", "error", arguments={"validValues": ["a"]}), "id": "same"},
        {**library("invalidValues", "error", arguments={"validValues": ["b"]}), "id": "same"},
    ]
    with pytest.raises(ValueError, match="another rule is named 'event_id.same' too"):
        compile_contract(routed(contract))


def test_a_percent_threshold_is_not_zero_tolerance(contract):
    column(contract, "event_id")["quality"] = [
        library("nullValues", "error", mustBeLessThan=1, unit="percent")
    ]
    with pytest.raises(ValueError, match="its unit is 'percent'"):
        compile_contract(routed(contract))
    column(contract, "event_id")["quality"] = [
        library("nullValues", "error", mustBeLessThan=1, unit="rows")
    ]
    assert compile_contract(routed(contract))[0].dead_letter_topic == TOPIC


def test_the_dead_letter_may_not_be_the_topic_the_job_reads(contract):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    source = contract["builds"][0]["properties"]["stream"]["topic"]
    with pytest.raises(ValueError, match="is the topic the job reads"):
        compile_contract(routed(contract, topic=source))


def test_an_empty_rule_list_stays_in_the_schema_a_digest_covers_and_a_rule_does_not():
    """A build that wrote ``quality: []`` before rules could compile keeps the bytes it had."""
    from fluid_build.streaming.rules import without_rules

    schema = [
        {"name": "a", "quality": [], "validationRules": None, "type": "string"},
        {"name": "b", "quality": [{"id": "r"}], "validationRules": [{"type": "enum"}]},
    ]
    assert without_rules(schema) == [
        {"name": "a", "quality": [], "validationRules": None, "type": "string"},
        {"name": "b"},
    ]


def test_a_label_that_shares_a_rule_key_stays_in_the_schema_a_digest_covers():
    """Only the places a rule is declared are stripped: a column label ``quality: gold`` is data."""
    from fluid_build.streaming.rules import without_rules

    schema = [
        {
            "name": "a",
            "labels": {"quality": "gold", "validationRules": "none"},
            "quality": [{"id": "r"}],
            "fields": [{"name": "b", "quality": [{"id": "s"}], "tags": {"quality": "gold"}}],
        }
    ]
    assert without_rules(schema) == [
        {
            "name": "a",
            "labels": {"quality": "gold", "validationRules": "none"},
            "fields": [{"name": "b", "tags": {"quality": "gold"}}],
        }
    ]


def test_a_column_with_placeholders_has_its_value_rules_refused(contract):
    """A placeholder is exempt from the column's checks; the job reads none of it."""
    col = column(contract, "event_id")
    col["placeholders"] = {"prefixes": ["TBD_"]}
    col["validationRules"] = [{"type": "regex", "constraint": r"^evt-\d+$"}]
    with pytest.raises(ValueError, match="event_id declares placeholders"):
        compile_contract(routed(contract))


@pytest.mark.parametrize("label", ["confidential", "Restricted"])
def test_a_classified_contract_cannot_send_whole_rows_to_a_topic(contract, label):
    column(contract, "event_id")["validationRules"] = [{"type": "enum", "constraint": "a"}]
    contract.setdefault("metadata", {})["classification"] = label
    with pytest.raises(ValueError, match="the topic would hold every column in the clear"):
        compile_contract(routed(contract))
    contract["metadata"]["classification"] = "internal"
    assert compile_contract(routed(contract))[0].dead_letter_topic == TOPIC


def test_two_value_rules_of_one_type_on_a_column_are_named_by_their_place(contract):
    column(contract, "event_id")["validationRules"] = [
        {"type": "regex", "constraint": r"^evt-"},
        {"type": "regex", "constraint": r"\d$"},
    ]
    dead = inserts(routed(contract))[1]
    assert "THEN 'event_id.regex[0]' END" in dead and "THEN 'event_id.regex[1]' END" in dead
