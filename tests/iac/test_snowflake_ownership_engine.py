# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--adopt-tables`` for Snowflake in the OpenTofu engine, with ``tofu`` faked.

An object the contract names that already exists, and that the state does not hold, is
re-attached when its comment names this product, and otherwise needs the flag. The same flow
runs against the real ``tofu`` and Snowflake in ``test_snowflake_ownership_live.py``.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin

from .test_snowflake_adoption import _planned

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_LOG = logging.getLogger("test.iac.snowflake_ownership")
PRODUCT = "library.loans"
DATABASE = "snowflake_database.library_loans_LIBRARY_DB"
SCHEMA = "snowflake_schema.library_loans_LIBRARY_DB_CIRC"
TABLE = "snowflake_table.library_loans_LIBRARY_DB_CIRC_LOANS"
TABLE_NAME = '"LIBRARY_DB"."CIRC"."LOANS"'
_NIGHTLY = '"LIBRARY_DB"."CIRC"."NIGHTLY"'

CONTRACT: Dict[str, Any] = {
    "id": PRODUCT,
    "name": "Loans",
    "exposes": [
        {
            "exposeId": "loans",
            "binding": {
                "platform": "snowflake",
                "format": "snowflake_table",
                "location": {"database": "LIBRARY_DB", "schema": "CIRC", "table": "LOANS"},
            },
            "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
        }
    ],
}


def _imported(
    address: str, kind: str, actions: List[str], before: Dict[str, Any], after: Dict[str, Any]
) -> Dict[str, Any]:
    return {
        "address": address,
        "mode": "managed",
        "type": kind,
        "change": {
            "actions": actions,
            "before": before,
            "after": after,
            "after_unknown": {"show_output": True},
            "importing": {"id": "x"},
        },
    }


def _plan_of(*changes: Dict[str, Any]) -> Dict[str, Any]:
    return {"resource_changes": list(changes)}


def _marker_update(address: str, kind: str, before: Optional[str] = None) -> Dict[str, Any]:
    return _imported(
        address,
        kind,
        ["update"],
        {"name": "x", "comment": before},
        {"name": "x", "comment": f"FLUID product: {PRODUCT}"},
    )


@pytest.fixture
def tofu(monkeypatch, tmp_path):
    """A faked ``tofu``: ``exists`` is what the cloud holds, ``state`` the values the look-up
    imports (an address with none has no comment), ``shown`` the saved plan."""
    calls: Dict[str, Any] = {
        "exists": {TABLE},
        "state": {},
        "in_state": [],
        "import": [],
        "state_rm": [],
        "plans": [],
        "apply": 0,
        "shown": _plan_of(_marker_update(TABLE, "snowflake_table", "made by hand")),
        "summary": {"add": 0, "change": 1, "remove": 0},
        "import_error": "Error: Cannot import non-existent remote object",
    }
    for name in ("FLUID_STATE_BACKEND", "OPENLINEAGE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(engine, "native_actions", lambda *a, **k: [])
    monkeypatch.setattr(engine, "credential_report", lambda plugin, env: ([], []))
    runner = engine.runner

    def ok(command: str, events: Optional[List[Dict[str, Any]]] = None):
        return runner.TofuResult(command, 0, "", "", events=events or [])

    def tofu_import(workdir, address, resource_id, *, env=None):
        calls["import"].append((address, resource_id))
        if address in calls["exists"]:
            return ok("import")
        said = calls["import_error"]
        return runner.TofuResult(
            "import", 1, "", said(address, resource_id) if callable(said) else said
        )

    def tofu_state_rm(workdir, addresses, *, env=None):
        calls["state_rm"].append(list(addresses))
        return ok("state-rm")

    def tofu_plan(workdir, *, out_file="tfplan", env=None):
        module = json.loads((Path(workdir) / "main.tf.json").read_text(encoding="utf-8"))
        calls["plans"].append(module)
        (Path(workdir) / out_file).write_bytes(b"saved plan")
        return ok("plan", [{"type": "change_summary", "changes": dict(calls["summary"])}])

    def tofu_apply(*a, **k):
        calls["apply"] += 1
        return calls.get("apply_result") or ok("apply")

    def state_resources(*a, **k):
        imported = {address for address, _ in calls["import"] if address in calls["exists"]}
        return [
            {"address": address, "values": calls["state"].get(address, {})}
            for address in sorted(imported)
        ]

    monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
    monkeypatch.setattr(runner, "tofu_init", lambda *a, **k: ok("init"))
    monkeypatch.setattr(runner, "tofu_state_list", lambda *a, **k: list(calls["in_state"]))
    monkeypatch.setattr(runner, "tofu_state_resources", state_resources)
    monkeypatch.setattr(runner, "tofu_import", tofu_import)
    monkeypatch.setattr(runner, "tofu_state_rm", tofu_state_rm)
    monkeypatch.setattr(runner, "tofu_plan", tofu_plan)
    monkeypatch.setattr(runner, "tofu_apply", tofu_apply)
    monkeypatch.setattr(runner, "tofu_show_plan", lambda *a, **k: calls["shown"])
    monkeypatch.chdir(tmp_path)
    return calls


def _args(tmp_path: Path, **over: Any) -> argparse.Namespace:
    plan = tmp_path / "contract-plan.json"
    if not plan.exists():
        plan.write_text(json.dumps({"contract": over.pop("contract", CONTRACT)}), encoding="utf-8")
    values: Dict[str, Any] = dict(
        contract=str(plan),
        env=None,
        provider=None,
        workspace_dir=str(tmp_path),
        state_backend=None,
        dry_run=False,
        allow_data_loss=False,
        no_verify_plan_binding=True,
        adopt_tables=False,
        mode=None,
    )
    values.update(over)
    return argparse.Namespace(**values)


def _imports(module: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(module.get("import") or [])


def _marked(tofu: Dict[str, Any], *addresses: str, product: Optional[str] = PRODUCT) -> None:
    for address in addresses:
        tofu["state"][address] = {"comment": f"FLUID product: {product}" if product else None}


# ── the refusal ─────────────────────────────────────────────────────────────


def test_a_table_another_product_made_is_refused_with_the_statement_that_marks_it(tofu, tmp_path):
    _marked(tofu, TABLE, product="library.returns")

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path), _LOG)

    error = raised.value
    assert error.event == "table_adoption_requires_flag"
    assert error.context["tables"] == [TABLE_NAME]
    assert error.context["error"].startswith("1 object(s) the contract names already exist")
    assert f"{TABLE_NAME} is marked for library.returns" in error.context["error"]
    text = json.dumps(error.context)
    assert f"ALTER TABLE {TABLE_NAME.replace(chr(34), chr(92) + chr(34))} SET COMMENT" in text
    assert "--adopt-tables" in text and "another name" in text
    # The catalog's way on for tables names Glue tables, so a refusal in the words of this
    # provider gives its own.
    assert error.suggestions and not [x for x in error.suggestions if "Glue" in x]
    assert [x for x in error.suggestions if "--adopt-tables" in x]
    assert tofu["plans"] == [] and tofu["apply"] == 0
    assert tofu["state_rm"] == [[TABLE]]


def test_a_database_a_schema_and_a_table_nobody_marked_are_each_named(tofu, tmp_path):
    tofu["exists"] = {DATABASE, SCHEMA, TABLE}

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path), _LOG)

    error = raised.value
    assert error.context["tables"] == sorted(['"LIBRARY_DB"', '"LIBRARY_DB"."CIRC"', TABLE_NAME])
    text = "\n".join(error.context["remediation"])
    for kind in ("DATABASE", "SCHEMA", "TABLE"):
        assert f"ALTER {kind} " in text
    assert sorted(sum(tofu["state_rm"], [])) == sorted([DATABASE, SCHEMA, TABLE])
    assert tofu["apply"] == 0


def test_only_the_objects_that_are_not_this_products_are_refused(tofu, tmp_path):
    tofu["exists"] = {DATABASE, SCHEMA, TABLE}
    _marked(tofu, DATABASE, SCHEMA)

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path), _LOG)

    assert raised.value.context["tables"] == [TABLE_NAME]
    assert tofu["apply"] == 0


def test_plan_tofu_refuses_the_same_object_and_writes_no_saved_plan(tofu, tmp_path):
    _marked(tofu, TABLE, product="library.returns")

    with pytest.raises(CLIError) as raised:
        engine.plan_with_opentofu(_args(tmp_path), _LOG, CONTRACT, str(tmp_path / "plan.json"))

    assert raised.value.event == "table_adoption_requires_flag"
    assert tofu["plans"] == [] and not (tmp_path / "plan.tfplan").exists()


# ── the objects that are its own ────────────────────────────────────────────


def test_objects_that_carry_this_products_marker_are_re_attached_without_the_flag(tofu, tmp_path):
    tofu["exists"] = {DATABASE, SCHEMA, TABLE}
    _marked(tofu, DATABASE, SCHEMA, TABLE)

    assert engine.apply_via_opentofu(_args(tmp_path), _LOG) == 0

    (module,) = tofu["plans"]
    assert _imports(module) == []
    assert tofu["state_rm"] == [] and tofu["apply"] == 1


def test_a_table_made_before_the_marker_is_re_attached_by_the_contract_it_records(tofu, tmp_path):
    record = f"FLUID contract:\n```yaml\nexposes:\n- id: loans\nid: {PRODUCT}\n```"
    tofu["state"][TABLE] = {"comment": record}

    assert engine.apply_via_opentofu(_args(tmp_path), _LOG) == 0

    assert tofu["state_rm"] == [] and tofu["apply"] == 1


def test_an_object_forge_wrote_without_a_product_is_refused_and_says_so(tofu, tmp_path):
    tofu["state"][TABLE] = {"comment": "FLUID classification:\n- fluid_layer: Gold"}

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path), _LOG)

    assert raised.value.context["unnamed"] == [TABLE_NAME]
    assert "without naming a single product" in raised.value.context["error"]


# ── the flag ────────────────────────────────────────────────────────────────


def test_with_the_flag_an_object_nobody_marked_is_planned_through_an_import_block(
    tofu, tmp_path, capfd, caplog
):
    with caplog.at_level(logging.WARNING):
        assert engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG) == 0

    assert [r for r in caplog.records if "table_adoption_accepted" in r.getMessage()]
    (module,) = tofu["plans"]
    (block,) = _imports(module)
    assert block["to"] == TABLE
    assert tofu["state_rm"] == [[TABLE]] and tofu["apply"] == 1
    out = " ".join(capfd.readouterr().out.split())
    said = f"{TABLE_NAME}: the plan imports it without replacing it, and nothing of it is compared"
    assert said in out and "matches the contract" not in out
    assert "names another product" not in out
    assert "and changes in place: comment" in out


def test_with_the_flag_the_run_names_the_product_the_object_is_marked_for(tofu, tmp_path, capfd):
    _marked(tofu, TABLE, product="garden.plots")

    assert engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG) == 0

    out = " ".join(capfd.readouterr().out.split())
    assert "Its comment names another product: garden.plots" in out


def test_a_refused_database_and_schema_name_the_way_to_declare_them_referenced(tofu, tmp_path):
    tofu["exists"] = {DATABASE, SCHEMA}

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path), _LOG)

    text = " ".join(raised.value.context["remediation"])
    assert "packaging.containers.database or packaging.containers.schema to shared" in text
    assert "packaging.pool" in text
    # A block isolates what it does not list, and an isolated warehouse is created.
    assert "Give database, schema and warehouse an entry each" in text
    assert "looks it up" not in text


def test_with_the_flag_an_object_the_plan_replaces_is_refused_in_the_words_of_snowflake(
    tofu, tmp_path
):
    replaced = _imported(
        TABLE, "snowflake_table", ["delete", "create"], {"name": "LOANS"}, {"name": "LOANS"}
    )
    tofu["shown"] = _plan_of(replaced)

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG)

    error = raised.value
    assert error.event == "table_adoption_mismatch"
    assert (
        "which drops it, what it holds and the grants, tags and policies set on it"
        in error.context["error"]
    )
    assert "Lake Formation" not in error.context["error"]
    assert error.context["error"].startswith("1 of the 1 object(s) to adopt differ")
    assert "Align exposes" not in json.dumps(error.context)
    assert error.suggestions == ["Nothing was imported or applied: the objects are as they were"]
    assert [x for x in error.context["remediation"] if "another name" in x]
    assert tofu["apply"] == 0


def test_a_dry_run_with_the_flag_reviews_the_object_and_applies_nothing(tofu, tmp_path):
    assert engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True, dry_run=True), _LOG) == 0

    assert tofu["apply"] == 0 and tofu["state_rm"] == [[TABLE]]


def test_with_the_flag_an_object_this_product_made_is_not_reviewed(tofu, tmp_path):
    _marked(tofu, TABLE)
    tofu["shown"] = _plan_of()

    assert engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG) == 0

    assert tofu["apply"] == 1


class _Broken:
    def adoption_refusal(self, *args: Any) -> Any:
        raise RuntimeError("no words")


@pytest.mark.parametrize("plugin", [_Broken(), None])
def test_a_plugin_with_no_usable_words_is_refused_in_the_words_of_the_engine(plugin) -> None:
    from types import SimpleNamespace

    from fluid_build.cli._apply_table_adoption import Foreign, refuse_unless_asked

    block = SimpleNamespace(to=TABLE, table=TABLE_NAME)
    with pytest.raises(CLIError) as raised:
        refuse_unless_asked(
            argparse.Namespace(adopt_tables=False), Foreign([block]), CONTRACT, plugin
        )

    error = raised.value
    assert error.event == "table_adoption_requires_flag"
    assert error.context["error"].startswith("1 table(s) the contract names already exist")
    assert [x for x in error.suggestions if "Glue" in x]


# ── what is adopted behind the container ────────────────────────────────────


def _policy_contract() -> Dict[str, Any]:
    contract = json.loads(json.dumps(CONTRACT))
    expose = contract["exposes"][0]
    expose["contract"]["schema"].append({"name": "BRANCH", "type": "string"})
    row_filter = {"principal": "role:VOLUNTEER", "where": "BRANCH = 'NORTH'"}
    expose["policy"] = {"authz": {"rowFilters": [row_filter]}}
    return contract


def _behind_the_container(kind: str, monkeypatch) -> Dict[str, Any]:
    """A run whose module holds a row access policy or a task as well: ``(contract, address)``
    of the object that is adopted only in a database and a schema the module creates."""
    contract = _policy_contract() if kind == "policy" else json.loads(json.dumps(CONTRACT))
    actions = _planned() if kind == "task" else []
    monkeypatch.setattr(engine, "native_actions", lambda *a, **k: actions)
    blocks = get_iac_plugin("snowflake").discover_imports(contract, actions)
    prefix = "snowflake_row_access_policy." if kind == "policy" else "snowflake_task."
    return contract, next(b.to for b in blocks if b.to.startswith(prefix))


def _id_of(contract: Dict[str, Any], address: str) -> str:
    """The path ``address`` is imported by: forge makes the name of a derived policy."""
    actions = _planned() if address.startswith("snowflake_task.") else []
    blocks = get_iac_plugin("snowflake").discover_imports(contract, actions)
    return next(b.id for b in blocks if b.to == address)


@pytest.mark.parametrize("kind", ["policy", "task"])
def test_a_policy_or_a_task_behind_a_database_and_schema_nobody_marked_is_not_adopted(
    tofu, tmp_path, monkeypatch, kind
):
    """The container is checked first: a run that is refused on it adopts nothing, so the
    policy or the task that exists in it goes back with the rest."""
    contract, address = _behind_the_container(kind, monkeypatch)
    tofu["exists"] = {DATABASE, SCHEMA, address}

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, contract=contract), _LOG)

    name = _id_of(contract, address)
    assert name == _NIGHTLY or name.startswith('"LIBRARY_DB"."CIRC"."FLUID_RF_')
    assert raised.value.event == "table_adoption_requires_flag"
    assert raised.value.context["tables"] == sorted(['"LIBRARY_DB"', '"LIBRARY_DB"."CIRC"', name])
    assert address in {a for a, _ in tofu["import"]}  # it was looked up ...
    assert address in sum(tofu["state_rm"], [])  # ... and handed back
    assert tofu["apply"] == 0


@pytest.mark.parametrize("kind", ["policy", "task"])
def test_a_policy_or_a_task_that_carries_this_products_marker_is_re_attached(
    tofu, tmp_path, monkeypatch, kind
):
    contract, address = _behind_the_container(kind, monkeypatch)
    tofu["exists"] = {DATABASE, SCHEMA, address}
    _marked(tofu, DATABASE, SCHEMA, address)

    assert engine.apply_via_opentofu(_args(tmp_path, contract=contract), _LOG) == 0

    assert address in {a for a, _ in tofu["import"]}
    assert tofu["state_rm"] == [] and tofu["apply"] == 1


@pytest.mark.parametrize("product", ["garden.plots", None], ids=["another-product", "no-marker"])
@pytest.mark.parametrize("kind", ["policy", "task"])
def test_a_policy_or_a_task_in_containers_the_state_holds_is_looked_at_itself(
    tofu, tmp_path, monkeypatch, kind, product
):
    """The database and schema are in state, so nothing asks about them: the object that exists
    under the declared name is asked, and one that is not this product's is left as it is."""
    contract, address = _behind_the_container(kind, monkeypatch)
    tofu["in_state"] = [DATABASE, SCHEMA]
    tofu["exists"] = {address}
    _marked(tofu, address, product=product)

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, contract=contract), _LOG)

    name = _id_of(contract, address)
    assert name == _NIGHTLY or name.startswith('"LIBRARY_DB"."CIRC"."FLUID_RF_')
    statement = "ALTER ROW ACCESS POLICY" if kind == "policy" else "ALTER TASK"
    error = raised.value
    assert error.event == "table_adoption_requires_flag"
    assert error.context["tables"] == [name]
    assert (f"{name} is marked for garden.plots" in error.context["error"]) is bool(product)
    assert statement in json.dumps(error.context["remediation"])
    assert sum(tofu["state_rm"], []) == [address]
    assert tofu["plans"] == [] and tofu["apply"] == 0


@pytest.mark.parametrize("kind", ["policy", "task"])
def test_a_policy_or_a_task_the_module_makes_carries_the_marker(kind, monkeypatch):
    contract, address = _behind_the_container(kind, monkeypatch)
    actions = _planned() if kind == "task" else []

    module = get_iac_plugin("snowflake").emit(contract, actions)

    section, _, key = address.partition(".")
    assert module[section][key]["comment"] == f"FLUID product: {PRODUCT}"


# ── the other paths of the same check ───────────────────────────────────────


def test_a_plan_the_run_cannot_read_is_refused_in_the_words_of_the_plugin(tofu, tmp_path):
    tofu["shown"] = None

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG)

    error = raised.value
    assert error.event == "table_adoption_mismatch"
    assert "so the objects to adopt (" in error.context["error"]
    assert error.suggestions == ["Nothing was imported or applied: the objects are as they were"]
    assert tofu["apply"] == 0


def test_with_the_flag_an_import_that_fails_for_another_reason_stops_the_run_in_its_words(
    tofu, tmp_path
):
    tofu["import_error"] = "Error: the object could not be read"

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG)

    error = raised.value
    assert error.event == "opentofu_adoption_failed"
    assert "adopts an object only once it is known to exist" in error.context["why"]
    assert tofu["apply"] == 0


def test_taking_over_a_shared_container_is_not_the_word_of_the_flag_for_tables(tofu, tmp_path):
    """``--adopt-shared-container`` is about a pool the contract referenced; the container
    it takes over carries no marker for this product, so the object needs the flag too."""
    tofu["exists"] = {DATABASE, SCHEMA}

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, adopt_shared_container=True), _LOG)

    assert raised.value.event == "table_adoption_requires_flag"
    assert raised.value.context["tables"] == sorted(['"LIBRARY_DB"', '"LIBRARY_DB"."CIRC"'])
    assert tofu["apply"] == 0


class _RaisingHooks:
    """A plugin whose answers about a found table raise: the object is foreign, and the run is
    refused as for any foreign object."""

    def table_made_by_forge(self, values: Any, contract: Any) -> bool:
        raise RuntimeError("no answer")

    def table_names_no_product(self, values: Any) -> bool:
        raise RuntimeError("no answer")

    def table_marked_for(self, values: Any) -> str:
        raise RuntimeError("no answer")


def test_a_plugin_hook_that_raises_makes_the_object_foreign_not_the_run_crash(monkeypatch) -> None:
    from types import SimpleNamespace

    from fluid_build.cli._apply_table_adoption import foreign_tables

    block = SimpleNamespace(to=TABLE, table=TABLE_NAME)
    monkeypatch.setattr(
        engine.runner, "tofu_state_resources", lambda *a, **k: [{"address": TABLE, "values": {}}]
    )

    found = foreign_tables(_RaisingHooks(), [block], "/work", {}, CONTRACT)

    assert found.tables == [block] and found.unnamed == () and found.owners == {}


# ── a first apply with the flag, and an object nobody can see ───────────────

_PROVIDER_ABSENT = (
    'Error: failed to import {kind} with id "{quoted}": {reason}\n\n\n'
    '{kind}.x: Importing from ID "{quoted}"...\n'
)


def _provider_words(address: str, resource_id: str, reason: str = "object does not exist") -> str:
    """What ``tofu import`` prints when the object is not there: OpenTofu's words for a
    database, the provider's for the rest."""
    kind = address.split(".", 1)[0]
    if kind == "snowflake_database":
        return "Error: Cannot import non-existent remote object"
    quoted = resource_id.replace('"', '\\"')
    return _PROVIDER_ABSENT.format(kind=kind, quoted=quoted, reason=reason)


def _provider_words_with_no_database(address: str, resource_id: str) -> str:
    """The same on a first apply: the database and the schema around the object are missing."""
    if address.split(".", 1)[0] in ("snowflake_task", "snowflake_row_access_policy"):
        reason = "[errors.go:23] object does not exist or not authorized"
    else:
        reason = "[errors.go:22] object does not exist, or operation cannot be performed"
    return _provider_words(address, resource_id, reason)


def test_a_first_apply_with_the_flag_reads_the_providers_missing_object_as_absent(tofu, tmp_path):
    tofu["exists"] = set()
    tofu["import_error"] = _provider_words
    tofu["summary"] = {"add": 3, "change": 0, "remove": 0}

    assert engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG) == 0

    (module,) = tofu["plans"]
    assert _imports(module) == [] and tofu["state_rm"] == [] and tofu["apply"] == 1
    assert {address.split(".")[0] for address, _ in tofu["import"]} >= {
        "snowflake_schema",
        "snowflake_table",
    }


@pytest.mark.parametrize("words", [_provider_words, _provider_words_with_no_database])
@pytest.mark.parametrize("kind", ["policy", "task"])
def test_a_first_apply_with_the_flag_creates_a_policy_or_a_task_that_is_not_there(
    tofu, tmp_path, monkeypatch, kind, words
):
    contract, address = _behind_the_container(kind, monkeypatch)
    tofu["exists"] = set()
    tofu["import_error"] = words
    tofu["summary"] = {"add": 4, "change": 0, "remove": 0}

    assert (
        engine.apply_via_opentofu(_args(tmp_path, contract=contract, adopt_tables=True), _LOG) == 0
    )

    assert address in {a for a, _ in tofu["import"]}  # it was looked up ...
    (module,) = tofu["plans"]
    assert _imports(module) == [] and tofu["apply"] == 1  # ... and left for the apply to create


def test_an_object_the_role_cannot_see_is_never_adopted_and_the_apply_fails_with_the_hint(
    tofu, tmp_path
):
    """The provider lists only what a role sees, so an object that exists and that the role
    cannot see reads as missing. It is not adopted: the apply creates it, Snowflake refuses, and
    the failure says to make sure whose it is."""
    from fluid_build.iac import runner

    tofu["exists"] = set()
    tofu["import_error"] = _provider_words
    tofu["apply_result"] = runner.TofuResult(
        "apply",
        1,
        "",
        "",
        [
            {
                "diagnostic": {
                    "severity": "error",
                    "address": TABLE,
                    "summary": "003041 (42710): SQL compilation error: Table 'LOANS' already "
                    "exists, but current role has no privileges on it.",
                    "detail": "",
                }
            }
        ],
    )

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, adopt_tables=True), _LOG)

    (module,) = tofu["plans"]
    assert _imports(module) == [] and tofu["state_rm"] == []  # nothing adopted, nothing in state
    assert [x for x in raised.value.suggestions if "First make sure it is this product's" in x]
