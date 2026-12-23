# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake adoption: the objects the module creates are imported when they already exist.

``discover_imports`` reads the addresses from what ``emit`` returns, so each block is checked
against the module for the same inputs: a block whose address the emitter does not write would
fail ``tofu`` with "Configuration for import target does not exist".
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Dict, List, Sequence, Tuple

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.naming import TofuExpr, tofu_ref
from fluid_build.iac.providers import snowflake_adoption

from .test_snowflake_governance import _contract as governed_contract

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_ROLE = "arn:aws:iam::123456789012:role/gym"
_OWNED = {"mode": "isolated", "pool": "civic-pool"}
_TAGS = "snowflake_tag."


def _plugin() -> Any:
    return get_iac_plugin("snowflake")


def _expose(fmt: str = "snowflake_table", **location: Any) -> Dict[str, Any]:
    base = {"database": "LIBRARY_DB", "schema": "CIRC", "table": "LOANS"}
    base.update(location)
    return {
        "exposeId": "loans",
        "binding": {"platform": "snowflake", "format": fmt, "location": base},
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
    }


def _contract(expose: Dict[str, Any] | None = None, **changes: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {"id": "library.loans", "exposes": [expose or _expose()]}
    contract.update(changes)
    return contract


def _planned(database: str = "LIBRARY_DB", schema: str = "CIRC") -> List[Dict[str, Any]]:
    where = {"database": database, "schema": schema}
    return [
        {
            "op": "sf.task.ensure",
            "name": "NIGHTLY",
            "sql": "SELECT 1",
            "schedule": "0 0 * * * UTC",
            "after": [],
            **where,
        },
        {"op": "sf.stream.ensure", "name": "LOANS_STREAM", "source_table": "LOANS", **where},
        {"op": "sf.view.ensure", "name": "RECENT_V", "query": "SELECT 1", **where},
    ]


def _policies() -> Dict[str, Any]:
    return {
        "policies": {
            "masking": [
                {
                    "name": "MASK_EMAIL",
                    "body": "'***'",
                    "signature": "(VAL VARCHAR) RETURNS VARCHAR",
                }
            ],
            "row_access": [
                {
                    "name": "BRANCH_ONLY",
                    "condition": "TRUE",
                    "signature": "(VAL VARCHAR) RETURNS BOOLEAN",
                }
            ],
        }
    }


def _pairs(blocks: Sequence[Any]) -> List[Tuple[str, str]]:
    """The ``(address, id)`` of each block that is not a tag (the tag tests own those)."""
    return [(b.to, b.id) for b in blocks if not b.to.startswith(_TAGS)]


def _adopted(contract: Dict[str, Any], actions: Sequence[Any] = ()) -> List[Tuple[str, str]]:
    return _pairs(_plugin().discover_imports(contract, actions))


def _types(pairs: Sequence[Tuple[str, str]]) -> List[str]:
    return [address.split(".")[0] for address, _ in pairs]


def test_an_owned_warehouse_is_not_adopted() -> None:
    """The ownership check that runs before every apply reads the import candidates, and a
    warehouse candidate that does not exist yet reads as a container that changed hands: a
    product with state that adds an owned warehouse would be stopped with a false message."""
    contract = _contract(_expose(warehouse="LIBRARY_WH"), packaging=_OWNED)
    resources = _plugin().emit(contract)
    assert "snowflake_warehouse" in resources  # the module does create it
    assert "snowflake_warehouse" not in _types(_adopted(contract))


def test_a_planned_task_is_adopted_by_its_path_and_a_view_and_a_stream_are_not() -> None:
    assert _adopted(_contract(), _planned()) == [
        ("snowflake_database.library_loans_LIBRARY_DB", "LIBRARY_DB"),
        ("snowflake_schema.library_loans_LIBRARY_DB_CIRC", '"LIBRARY_DB"."CIRC"'),
        ("snowflake_table.library_loans_LIBRARY_DB_CIRC_LOANS", '"LIBRARY_DB"."CIRC"."LOANS"'),
        (
            "snowflake_task.library_loans_task_LIBRARY_DB_CIRC_NIGHTLY",
            '"LIBRARY_DB"."CIRC"."NIGHTLY"',
        ),
    ]


def test_a_view_of_the_views_list_is_not_adopted_materialized_or_not() -> None:
    """The provider re-creates a view after an import, and a tag or a row access policy set on it
    outside forge does not survive that: such a view is left to the failure hint."""
    plain = _planned()[2]
    materialized = {**plain, "op": "sf.view.materialized.ensure", "name": "TOTALS_V"}
    for action in (plain, materialized):
        assert "snowflake_view" in _plugin().emit(_contract(), [action])  # the module writes it
        assert "snowflake_view" not in _types(_adopted(_contract(), [action]))


def test_a_view_exposure_and_a_view_of_the_views_list_with_one_name_get_one_block() -> None:
    expose = _expose("snowflake_view", query="SELECT 2")
    del expose["binding"]["location"]["table"]
    expose["binding"]["location"]["view"] = "RECENT_V"
    pairs = _adopted(_contract(expose), [_planned()[2]])
    views = [address for address, _ in pairs if address.startswith("snowflake_view.")]
    assert views == ["snowflake_view.library_loans_LIBRARY_DB_CIRC_RECENT_V"]  # the exposure's


def test_a_declared_row_access_policy_is_adopted_and_a_masking_policy_is_not() -> None:
    contract = _contract(security=_policies())
    assert _adopted(contract)[-1:] == [
        (
            "snowflake_row_access_policy.library_loans_rowaccess_LIBRARY_DB_CIRC_BRANCH_ONLY",
            '"LIBRARY_DB"."CIRC"."BRANCH_ONLY"',
        ),
    ]


def test_the_row_access_policy_the_access_declarations_derive_is_adopted() -> None:
    pairs = _adopted(governed_contract())
    assert sorted(_types(pairs)) == [
        "snowflake_database",
        "snowflake_row_access_policy",
        "snowflake_schema",
        "snowflake_table",
    ]
    (policy,) = [rid for address, rid in pairs if "_policy." in address]
    assert policy.startswith('"LIBRARY_DB"."CIRC"."FLUID_RF_')


def test_what_the_provider_would_replace_or_cannot_be_checked_is_not_adopted() -> None:
    """A stream (re-created, losing what it has not delivered), a masking policy (replaced), an
    external volume and a Glue catalog integration (account level, unverifiable)."""
    left_out = {
        "snowflake_stream_on_table",
        "snowflake_masking_policy",
        "snowflake_external_volume",
        "snowflake_catalog_integration_aws_glue",
    }
    emitted: set = set()
    for contract, actions in (
        (_contract(security=_policies()), _planned()),
        (governed_contract(), ()),
        (_volume(), ()),
        (_glue(), ()),
    ):
        emitted |= set(_plugin().emit(contract, actions))
        assert not left_out & set(_types(_adopted(contract, actions)))
    assert left_out <= emitted  # each is written by the module, and left out on purpose


def test_referenced_containers_get_no_block() -> None:
    shared = {"mode": "shared", "pool": "civic-pool"}
    contract = _contract(_expose(warehouse="LIBRARY_WH"), packaging=shared)
    assert not {"snowflake_database", "snowflake_schema"} & set(_types(_adopted(contract)))


def test_nothing_in_a_database_or_schema_the_product_only_references_is_adopted() -> None:
    """Another product may own a task or a row filter of that name in a database or a schema
    the product only references, and adopting it would let this one rewrite it: the apply stops
    on it instead."""
    shared = {"mode": "shared", "pool": "civic-pool"}
    contract = _contract(packaging=shared, security=_policies())
    pairs = _adopted(contract, _planned())
    assert not {"snowflake_task", "snowflake_row_access_policy"} & set(_types(pairs))
    # the same contract with a database and a schema the module creates adopts both
    assert {"snowflake_task", "snowflake_row_access_policy"} <= set(
        _types(_adopted(_contract(security=_policies()), _planned()))
    )


def test_a_task_and_a_row_access_policy_need_a_database_and_a_schema_the_module_creates() -> None:
    """A task and a row access policy need both the database and the schema to be the module's."""
    schema_only = {"mode": "shared", "pool": "civic-pool", "containers": {"schema": "isolated"}}
    contract = _contract(packaging=schema_only, security=_policies())
    pairs = _adopted(contract, _planned())
    assert "snowflake_database" not in _types(pairs)
    assert not {"snowflake_task", "snowflake_row_access_policy"} & set(_types(pairs))


def test_a_task_whose_database_or_schema_is_not_the_created_one_is_not_adopted() -> None:
    """The pair is compared whole and as written: the same schema name in another database, the
    same database and another schema, and a name that differs only in case belong to something
    the module does not create."""
    contract = _contract()
    assert "snowflake_task" in _types(_adopted(contract, _planned()))
    for where in (
        {"database": "OTHER_DB", "schema": "CIRC"},
        {"database": "LIBRARY_DB", "schema": "OTHER"},
        {"database": "library_db", "schema": "CIRC"},
        {"database": "LIBRARY_DB", "schema": "circ"},
    ):
        assert "snowflake_task" not in _types(_adopted(contract, _planned(**where))), where


def test_the_blocks_come_in_a_stable_order_tasks_by_address_then_policies() -> None:
    tasks = [{**_planned()[0], "name": name} for name in ("ZETA_TASK", "ALPHA_TASK")]
    pairs = _adopted(_contract(security=_policies()), tasks)
    named = [rid.split(".")[-1] for address, rid in pairs if address.startswith("snowflake_task.")]
    assert named == ['"ALPHA_TASK"', '"ZETA_TASK"']
    assert _types(pairs)[-1] == "snowflake_row_access_policy"


@pytest.mark.parametrize(
    "name",
    ['BRANCH"ONLY', "BRANCH\nONLY", "BRANCH\N{RIGHT-TO-LEFT OVERRIDE}ONLY"],
    ids=["quote", "line-break", "override"],
)
def test_a_name_snowflake_cannot_take_quoted_gets_no_block(name: str) -> None:
    """A row access policy's name is the contract's text and is not refused by the emitter: no
    import id is written for one that cannot be quoted."""

    def resources(policy: str) -> Dict[str, Any]:
        return {
            "snowflake_database": {"d": {"name": "LIBRARY_DB"}},
            "snowflake_schema": {
                "s": {"name": "CIRC", "database": tofu_ref("snowflake_database.d.name")}
            },
            "snowflake_row_access_policy": {
                "p": {"name": policy, "database": "LIBRARY_DB", "schema": "CIRC"}
            },
        }

    assert list(snowflake_adoption.import_ids(resources("BRANCH_ONLY"))) == [
        ("snowflake_row_access_policy.p", '"LIBRARY_DB"."CIRC"."BRANCH_ONLY"')
    ]
    assert list(snowflake_adoption.import_ids(resources(name))) == []


@pytest.mark.parametrize("part", ["database", "schema"])
def test_a_container_name_snowflake_cannot_take_quoted_gets_no_block(part: str) -> None:
    names = {"database": "LIBRARY_DB", "schema": "CIRC"}
    names[part] = 'BAD"NAME'
    resources = {
        "snowflake_database": {"d": {"name": names["database"]}},
        "snowflake_schema": {
            "s": {"name": names["schema"], "database": tofu_ref("snowflake_database.d.name")}
        },
        "snowflake_task": {
            "t": {"name": "NIGHTLY", "database": names["database"], "schema": names["schema"]}
        },
    }
    assert list(snowflake_adoption.import_ids(resources)) == []


def test_an_emitter_reference_with_a_final_newline_names_nothing() -> None:
    """A reference is read whole: one that ends in a line break is not the emitter's, so it names
    no database and the task in it is not adopted."""
    odd = TofuExpr("${snowflake_database.d.name}\n")
    resources = {
        "snowflake_database": {"d": {"name": "LIBRARY_DB"}},
        "snowflake_schema": {"s": {"name": "CIRC", "database": odd}},
        "snowflake_task": {"t": {"name": "NIGHTLY", "database": "LIBRARY_DB", "schema": "CIRC"}},
    }
    assert list(snowflake_adoption.import_ids(resources)) == []


def test_a_string_of_the_contract_shaped_like_a_reference_is_text() -> None:
    """Only the emitter's own reference names a database the module creates. The same text in a
    body, from the contract, is a literal name: no created schema has it."""
    reference = "${snowflake_database.d.name}"

    def resources(schema_database: Any, task_database: str) -> Dict[str, Any]:
        return {
            "snowflake_database": {"d": {"name": "LIBRARY_DB"}},
            "snowflake_schema": {"s": {"name": "CIRC", "database": schema_database}},
            "snowflake_task": {
                "t": {"name": "NIGHTLY", "database": task_database, "schema": "CIRC"}
            },
        }

    emitter = tofu_ref("snowflake_database.d.name")
    assert list(snowflake_adoption.import_ids(resources(emitter, "LIBRARY_DB"))) == [
        ("snowflake_task.t", '"LIBRARY_DB"."CIRC"."NIGHTLY"')
    ]
    assert list(snowflake_adoption.import_ids(resources(reference, "LIBRARY_DB"))) == []
    assert list(snowflake_adoption.import_ids(resources(emitter, reference))) == []
    # a database the module only references is a literal in the schema body
    assert list(snowflake_adoption.import_ids(resources("LIBRARY_DB", "LIBRARY_DB"))) == []


def test_the_best_effort_read_logs_a_failure_spelled_and_without_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuses(*_: Any) -> Dict[str, Any]:
        raise ValueError("bad \x1b[2J name")

    with caplog.at_level(logging.WARNING):
        assert snowflake_adoption.imports_of(refuses, {}, []) == []
    (record,) = [r for r in caplog.records if "no import candidates" in r.getMessage()]
    assert "\x1b" not in record.getMessage()
    assert "\\x1b" in record.getMessage()
    assert record.exc_info is None  # the traceback goes to the debug log only


def test_a_name_with_a_dot_a_space_and_a_dollar_is_written_as_the_path_quotes_it() -> None:
    expose = _expose(database="GARDEN.DB", schema="BED 1", table="PLOTS$")
    action = {**_planned()[0], "database": "GARDEN.DB", "schema": "BED 1", "name": "water $ task.1"}
    pairs = dict(_adopted(_contract(expose, id="garden.plots", packaging=_OWNED), [action]))
    task = pairs["snowflake_task.garden_plots_task_GARDEN_DB_BED_1_water___task_1"]
    assert task == '"GARDEN.DB"."BED 1"."water $ task.1"'
    assert pairs["snowflake_schema.garden_plots_GARDEN_DB_BED_1"] == '"GARDEN.DB"."BED 1"'


def test_a_name_that_cannot_be_quoted_is_still_refused_before_anything_is_built() -> None:
    action = {**_planned()[0], "name": 'bad"name'}
    with pytest.raises(Exception, match="quoted Snowflake name"):
        _plugin().discover_imports(_contract(), [action])


def test_the_existing_blocks_are_unchanged() -> None:
    assert _adopted(_contract()) == [
        ("snowflake_database.library_loans_LIBRARY_DB", "LIBRARY_DB"),
        ("snowflake_schema.library_loans_LIBRARY_DB_CIRC", '"LIBRARY_DB"."CIRC"'),
        ("snowflake_table.library_loans_LIBRARY_DB_CIRC_LOANS", '"LIBRARY_DB"."CIRC"."LOANS"'),
    ]


def test_a_contract_the_emitter_refuses_keeps_the_blocks_it_planned_without_it() -> None:
    contract = _contract(security={"access_control": {"grants": "text"}})
    contract["metadata"] = "text"
    blocks = _plugin().discover_imports(contract, _planned())
    assert [b.to for b in blocks if b.to.startswith("snowflake_database.")]


_NO_BODY = "declares no view body"
_EMIT_LOGGER = "fluid_build.iac.providers.snowflake"


def _no_body_warnings(caplog: pytest.LogCaptureFixture) -> int:
    return sum(_NO_BODY in record.getMessage() for record in caplog.records)


def test_reading_the_module_for_its_addresses_does_not_repeat_a_warning_of_the_emit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``discover_imports`` emits the module to read its addresses and the apply emits it for
    real: a warning of the emit shows once, not once more for each read."""
    contract = _contract(_expose("snowflake_view"))
    with caplog.at_level(logging.WARNING, logger=_EMIT_LOGGER):
        _plugin().discover_imports(contract, ())
        assert _no_body_warnings(caplog) == 0
        _plugin().emit(contract, ())
    assert _no_body_warnings(caplog) == 1


def test_the_emit_warning_is_back_after_a_read_the_emitter_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    refused = _contract(security={"access_control": {"grants": "text"}})
    refused["metadata"] = "text"
    with caplog.at_level(logging.WARNING, logger=_EMIT_LOGGER):
        _plugin().discover_imports(refused, _planned())
        assert any("no import candidates" in record.getMessage() for record in caplog.records)
        _plugin().emit(_contract(_expose("snowflake_view")), ())
    assert _no_body_warnings(caplog) == 1


def _glue() -> Dict[str, Any]:
    expose = _expose("iceberg", database="GYM_DB", schema="CLASSES", table="ATTENDANCE")
    expose["binding"]["location"].update(catalog="glue", iam_role_arn=_ROLE, account="123456789012")
    return _contract(expose, id="gym.attendance")


def _volume() -> Dict[str, Any]:
    expose = _expose("iceberg", database="GYM_DB", schema="CLASSES", table="ATTENDANCE")
    expose["binding"]["location"].update(warehouse="s3://gym-store/a/", iam_role_arn=_ROLE)
    return _contract(expose, id="gym.attendance")


_CASES = {
    "warehouse": (_contract(_expose(warehouse="LIBRARY_WH"), packaging=_OWNED), ()),
    "task-stream-view": (_contract(), _planned()),
    "policies": (_contract(security=_policies()), ()),
    "governed-policies": (governed_contract(), ()),
    "all": (
        _contract(_expose(warehouse="LIBRARY_WH"), packaging=_OWNED, security=_policies()),
        _planned(),
    ),
}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_every_block_is_a_resource_the_emitter_writes(name: str) -> None:
    """The drift check: an address that ``emit`` does not return fails here, not in ``tofu``."""
    contract, actions = copy.deepcopy(_CASES[name])
    resources = _plugin().emit(contract, actions)
    blocks = _plugin().discover_imports(contract, actions)
    assert _pairs(blocks)
    for block in blocks:
        kind, key = block.to.split(".", 1)
        assert key in resources.get(kind, {}), block.to
        if kind in snowflake_adoption.ADOPTED_TYPES:  # the id ends with the body's own name
            assert block.id.endswith(f'."{resources[kind][key]["name"]}"'), block.to
    assert len({b.to for b in blocks}) == len(blocks)


def test_reading_the_module_for_its_addresses_builds_no_table_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table's comment dumps the whole contract, which costs more than linear in the number of
    exposures, and no address or id reads it: ``discover_imports`` leaves it out. The resources
    it reads hold the same addresses, and give the same ids, with and without it."""
    from fluid_build.iac.providers import snowflake as provider

    built: List[int] = []
    real = provider._build_horizon_table_comment

    def counting(*args: Any, **kwargs: Any) -> str:
        built.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(provider, "_build_horizon_table_comment", counting)
    contract, actions = copy.deepcopy(_CASES["all"])
    _plugin().discover_imports(copy.deepcopy(contract), actions)
    assert built == []
    _plugin().emit(copy.deepcopy(contract), actions)
    assert built  # the emit of the apply builds it
    count = len(built)
    with snowflake_adoption.reading_addresses():
        _plugin().emit(copy.deepcopy(contract), actions)
    assert len(built) == count

    for name in sorted(_CASES):
        contract, actions = copy.deepcopy(_CASES[name])
        full = _plugin().emit(copy.deepcopy(contract), actions)
        with snowflake_adoption.reading_addresses():
            quick = _plugin().emit(copy.deepcopy(contract), actions)
        assert {kind: sorted(body) for kind, body in quick.items()} == {
            kind: sorted(body) for kind, body in full.items()
        }, name
        assert list(snowflake_adoption.import_ids(quick)) == list(
            snowflake_adoption.import_ids(full)
        ), name


def test_every_type_the_module_writes_is_adopted_hinted_or_left_out_with_a_reason() -> None:
    """A type the emitter writes must be decided: adopted, named by the failure hint, handled
    by ``discover_imports`` itself, or left out for a stated reason. A new type that is none of
    them fails here."""
    from fluid_build.iac.providers.snowflake_adoption import ADOPTED_TYPES
    from fluid_build.iac.providers.snowflake_brownfield import _TYPES as HINTED

    from .conftest import function_action, procedure_action

    by_discover_imports = {
        "snowflake_database",
        "snowflake_schema",
        "snowflake_table",
        "snowflake_iceberg_table",
        "snowflake_tag",
    }
    created_again_without_error = {
        "snowflake_tag_association",
        "snowflake_grant_privileges_to_account_role",
    }
    left_out = {
        "snowflake_warehouse": "the ownership check reads a warehouse candidate as a flip",
    }
    decided = (
        set(ADOPTED_TYPES)
        | set(HINTED)
        | by_discover_imports
        | created_again_without_error
        | set(left_out)
    )
    emitted: set = set()
    actions = _planned() + [
        procedure_action("LIBRARY_DB", "CIRC"),
        function_action("LIBRARY_DB", "CIRC"),
    ]
    for contract, planned in (
        (
            _contract(_expose(warehouse="LIBRARY_WH"), packaging=_OWNED, security=_policies()),
            actions,
        ),
        (governed_contract(), ()),
        (_volume(), ()),
        (_glue(), ()),
    ):
        emitted |= set(_plugin().emit(copy.deepcopy(contract), planned))
    assert emitted - decided == set(), sorted(emitted - decided)
    assert not set(ADOPTED_TYPES) & set(HINTED)  # a type is adopted or hinted, not both


def test_the_marker_goes_ahead_of_a_comment_a_task_or_a_policy_holds() -> None:
    resources = {
        "snowflake_task": {"t": {"name": "NIGHTLY", "comment": "Nightly totals."}},
        "snowflake_row_access_policy": {"p": {"name": "BRANCH_ONLY"}},
    }
    snowflake_adoption.mark_adopted(resources, "library.loans")
    marker = "FLUID product: library.loans"
    assert resources["snowflake_task"]["t"]["comment"] == f"{marker}\n\nNightly totals."
    assert resources["snowflake_row_access_policy"]["p"]["comment"] == marker


def test_an_id_that_cannot_be_a_marker_leaves_the_comment_alone() -> None:
    resources = {"snowflake_task": {"t": {"name": "NIGHTLY"}}}
    snowflake_adoption.mark_adopted(resources, "library loans")
    assert "comment" not in resources["snowflake_task"]["t"]


# ── the tasks of a graph, each of which the marker updates ──────────────────


def _graph(**after: List[str]) -> Dict[str, List[str]]:
    """The tasks each task waits for in the module ``emit`` writes, by name, for tasks that run
    ``after`` others in a database and a schema the module creates."""
    task = _planned()[0]
    actions = [{**task, "name": name, "after": before} for name, before in after.items()]
    resources = _plugin().emit(_contract(), actions)
    assert "snowflake_database" in resources and "snowflake_schema" in resources
    tasks = resources["snowflake_task"]
    names = {f"snowflake_task.{key}": body["name"] for key, body in tasks.items()}
    return {
        body["name"]: [names[d] for d in body.get("depends_on", []) if d in names]
        for body in tasks.values()
    }


@pytest.mark.parametrize("root", ["LIBRARY_DB.CIRC.NIGHTLY", "NIGHTLY"], ids=["path", "name"])
def test_the_tasks_of_one_graph_are_changed_one_after_the_other(root: str) -> None:
    """The provider suspends a graph's root to change one of its tasks and starts it again, so
    two of them changed at once can meet a running root. A task outside a graph waits for none."""
    waits = _graph(REPORT=[root], CLEANUP=[root], NIGHTLY=[], ALONE=[])
    assert waits == {"REPORT": ["NIGHTLY"], "CLEANUP": ["REPORT"], "NIGHTLY": [], "ALONE": []}


def test_the_tasks_after_one_the_module_does_not_write_are_one_graph() -> None:
    outside = ["OTHER_DB.CIRC.NIGHTLY"]
    assert _graph(REPORT=outside, CLEANUP=outside) == {"REPORT": [], "CLEANUP": ["REPORT"]}


def test_the_tasks_of_a_cycle_wait_for_none() -> None:
    assert _graph(FIRST=["SECOND"], SECOND=["FIRST"]) == {"FIRST": [], "SECOND": []}
