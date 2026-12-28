# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schema ``PUBLIC``: forge only names it.

Snowflake creates ``PUBLIC`` with every database, so the module declares no
``snowflake_schema`` for it and forgets one an earlier version made. Nothing here talks to
Snowflake; the two tofu tests use OpenTofu's built-in ``terraform_data`` as the stand-in.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.attribution import keys
from fluid_build.cli import _apply_maintained_tables as maintained
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _apply_same_objects as same_objects
from fluid_build.cli import main
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import assemble_tofu_document, build_module, render_tofu_json
from fluid_build.iac.naming import safe_ident
from fluid_build.iac.providers import snowflake_retention
from fluid_build.iac.providers.snowflake_public import removed_addresses
from fluid_build.iac.same_objects import SameObjects
from fluid_build.iac.transition import detect_ownership_transitions

from .test_snowflake_ownership_engine import _args, tofu  # noqa: F401 - the fixture

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_CID = safe_ident("library.loans")


def _key(*parts: str) -> str:
    return safe_ident("_".join((_CID, *parts)))


_PUBLIC_KEY = _key("LIBRARY_DB", "PUBLIC")
_PUBLIC_ADDRESS = f"snowflake_schema.{_PUBLIC_KEY}"


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _plugin() -> Any:
    return get_iac_plugin("snowflake")


def _expose(
    schema: str = "PUBLIC",
    table: str = "LOANS",
    database: str = "LIBRARY_DB",
    expose_id: str = "loans",
    governed: bool = False,
    **extra: Any,
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": schema, "table": table},
            "principals": {"group:volunteers": "VOLUNTEER"},
        },
        "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
    }
    if governed:
        expose["policy"] = {"authz": {"readers": ["group:volunteers"]}}
    expose.update(extra)
    return expose


def _contract(*exposes: Dict[str, Any], **changes: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {"id": "library.loans", "exposes": list(exposes or [_expose()])}
    contract.update(changes)
    return contract


def _shared(*containers: str) -> Dict[str, Any]:
    return {"pool": "civic-pool", "containers": {name: "shared" for name in containers}}


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(_plugin(), copy.deepcopy(contract)))


def _removed(module: Dict[str, Any]) -> List[str]:
    return [block["from"] for block in module.get("removed", [])]


def _schemas(module: Dict[str, Any]) -> Dict[str, Any]:
    return module.get("resource", {}).get("snowflake_schema", {})


def _state(address: str, name: Optional[str] = "PUBLIC", **values: Any) -> Dict[str, Any]:
    kind, _, resource = address.partition(".")
    return {
        "address": address,
        "mode": "managed",
        "type": kind,
        "name": resource,
        "values": {"name": name, **values},
    }


# ---------------------------------------------------------------------------- the module


def test_public_is_named_and_forgotten_never_declared() -> None:
    module = _module(_contract())
    assert _schemas(module) == {}
    assert _removed(module) == [_PUBLIC_ADDRESS]
    assert module["removed"][0]["lifecycle"] == {"destroy": False}
    table = next(iter(module["resource"]["snowflake_table"].values()))
    assert table["schema"] == "PUBLIC"


def test_lower_case_public_stays_a_schema_of_the_product() -> None:
    module = _module(_contract(_expose(schema="public")))
    assert [body["name"] for body in _schemas(module).values()] == ["public"]
    assert "removed" not in module


def test_a_shared_public_is_forgotten_too() -> None:
    module = _module(_contract(packaging=_shared("schema")))
    assert _schemas(module) == {}
    assert _removed(module) == [_PUBLIC_ADDRESS]


def test_a_declared_address_is_never_forgotten() -> None:
    contract = _contract(
        _expose(database="A_B", schema="PUBLIC"),
        _expose(database="A", schema="B_PUBLIC", table="OTHER", expose_id="other"),
    )
    with pytest.raises(UnsupportedBindingError):
        _module(contract)
    assert removed_addresses(contract) == []


def test_public_stays_the_tag_home_beside_a_second_schema() -> None:
    contract = _contract(_expose(), _expose(schema="ZED", table="DUES", expose_id="dues"))
    tags = _module(contract)["resource"]["snowflake_tag"]
    assert {tag["schema"] for tag in tags.values()} == {"PUBLIC"}
    database = "${snowflake_database." + _key("LIBRARY_DB") + ".name}"
    assert {tag["database"] for tag in tags.values()} == {database}
    assert sorted(tags) == sorted(_module(_contract())["resource"]["snowflake_tag"])


def test_usage_on_public_keeps_its_address_and_waits_for_the_database() -> None:
    module = _module(_contract(_expose(governed=True)))
    grants = module["resource"]["snowflake_grant_privileges_to_account_role"]
    usage = grants[safe_ident(f"{_CID}_usage_schema_VOLUNTEER_{_PUBLIC_KEY}")]
    assert usage["on_schema"] == {"schema_name": '"LIBRARY_DB"."PUBLIC"'}
    assert usage["depends_on"] == [f"snowflake_database.{_key('LIBRARY_DB')}"]
    assert "snowflake_schema." not in json.dumps(module["resource"])


def test_guards_and_kind_reads_do_not_refer_to_public() -> None:
    expose = _expose()
    expose["binding"]["properties"] = {snowflake_retention.PROPERTY: 7}
    module = _module(_contract(expose))
    assert "snowflake_schema." not in json.dumps([module["resource"], module["data"]])
    reads = module["data"]["snowflake_tables"].values()
    assert {read["in"][0]["schema"] for read in reads} == {'"LIBRARY_DB"."PUBLIC"'}


def test_the_native_planner_does_not_ensure_public() -> None:
    from fluid_build.providers.snowflake.plan.planner import _plan_infrastructure

    contract = _contract()
    actions = _plan_infrastructure(contract, "acct", "WH", "LIBRARY_DB", "PUBLIC", None)
    assert [a["op"] for a in actions] == ["sf.database.ensure"]


def _everything_in_public(schema: str = "PUBLIC") -> Dict[str, Any]:
    """A table with a mask and a row filter, and a task, all in one schema."""
    expose = _expose(schema=schema, governed=True)
    expose["contract"]["schema"].append({"name": "member_email", "type": "string"})
    expose["policy"]["authz"]["columnRestrictions"] = [
        {
            "principal": "group:volunteers",
            "columns": ["member_email"],
            "access": "mask",
            "mask": "last_four",
        }
    ]
    expose["policy"]["authz"]["rowFilters"] = [
        {"principal": "group:volunteers", "where": "loan_id > 0"}
    ]
    return _contract(expose)


def _task(schema: str) -> List[Dict[str, Any]]:
    return [
        {
            "op": "sf.task.ensure",
            "name": "NIGHTLY",
            "sql": "SELECT 1",
            "schedule": "0 0 * * * UTC",
            "after": [],
            "database": "LIBRARY_DB",
            "schema": schema,
        }
    ]


def _resources(schema: str = "PUBLIC") -> Dict[str, Dict[str, Any]]:
    """``{address: body}`` of the module of :func:`_everything_in_public`."""
    emitted = _plugin().emit(_everything_in_public(schema), _task(schema))
    return {f"{kind}.{key}": body for kind, items in emitted.items() for key, body in items.items()}


def test_everything_in_public_waits_for_the_database() -> None:
    resources = _resources()
    database = f"snowflake_database.{_key('LIBRARY_DB')}"

    def reaches(address: str, seen: set) -> bool:
        if address == database:
            return True
        text = json.dumps(resources[address])
        refs = set(re.findall(r"snowflake_[a-z_]+\.[A-Za-z0-9_-]+", text)) & set(resources)
        seen.add(address)
        return any(reaches(ref, seen) for ref in refs - seen)

    kinds = {address.partition(".")[0] for address in resources}
    assert {
        "snowflake_table",
        "snowflake_task",
        "snowflake_tag",
        "snowflake_row_access_policy",
        "snowflake_masking_policy",
    } <= kinds
    assert [a for a in resources if not reaches(a, set())] == []


def _resolved(resources: Dict[str, Any]) -> Dict[str, Any]:
    """The bodies with every reference replaced by the text it stands for, ``depends_on``
    left out: what the provider is sent, and what an upgrade compares with the state."""

    def text(match: "re.Match[str]") -> str:
        body = resources[match.group(1)]
        if match.group(2) == "name":
            return str(text_in(body["name"]))
        parts = [body.get("database"), body.get("schema"), body["name"]]
        return ".".join(f'"{text_in(part)}"' for part in parts if part)

    def text_in(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: text_in(v) for k, v in value.items() if k != "depends_on"}
        if isinstance(value, list):
            return [text_in(v) for v in value]
        if not isinstance(value, str):
            return value
        return re.sub(
            r"\$\{(snowflake_[a-z_]+\.[A-Za-z0-9_-]+)\.(name|fully_qualified_name)\}",
            text,
            value,
        )

    return {address: text_in(body) for address, body in resources.items()}


def test_an_upgrade_sends_the_same_text_as_the_references_did() -> None:
    """A declared schema's ``name`` and ``fully_qualified_name`` against the text that stands
    for ``PUBLIC``: the same strings, so an upgrade has nothing to replace. A declared schema
    with another name stands in for what an earlier version emitted."""
    before = _resolved(_resources("CIRC"))
    declared = f"snowflake_schema.{_key('LIBRARY_DB', 'CIRC')}"
    del before[declared]
    assert json.loads(json.dumps(before).replace("CIRC", "PUBLIC")) == _resolved(_resources())


# ---------------------------------------------------------------------------- imports


def test_public_is_no_import_candidate_and_holds_the_tags() -> None:
    blocks = _plugin().discover_imports(_contract())
    assert not [b for b in blocks if b.to.startswith("snowflake_schema.")]
    tags = [b for b in blocks if b.to.startswith("snowflake_tag.")]
    assert tags
    for block in tags:
        assert block.id.startswith('{}."PUBLIC".')
        assert block.id_from == (
            f"snowflake_database.{_key('LIBRARY_DB')}",
            "fully_qualified_name",
        )


def test_a_shared_database_imports_no_tag_from_public() -> None:
    blocks = _plugin().discover_imports(_contract(packaging=_shared("database")))
    assert not [b for b in blocks if b.to.startswith("snowflake_tag.")]


def test_a_shared_database_still_imports_tags_of_another_schema() -> None:
    contract = _contract(_expose(schema="CIRC"), packaging=_shared("database"))
    blocks = _plugin().discover_imports(contract)
    assert [b for b in blocks if b.to.startswith("snowflake_tag.")]


def test_a_task_in_public_of_a_created_database_is_still_a_candidate() -> None:
    actions = [
        {
            "op": "sf.task.ensure",
            "name": "NIGHTLY",
            "sql": "SELECT 1",
            "schedule": "0 0 * * * UTC",
            "after": [],
            "database": "LIBRARY_DB",
            "schema": "PUBLIC",
        }
    ]
    blocks = _plugin().discover_imports(_contract(), actions)
    assert [b.id for b in blocks if b.to.startswith("snowflake_task.")] == [
        '"LIBRARY_DB"."PUBLIC"."NIGHTLY"'
    ]


# ---------------------------------------------------------------------------- the state


def test_a_state_public_the_contract_left_is_forgotten_by_object() -> None:
    module = _module(_contract(_expose(schema="CIRC")))
    state = [_state("snowflake_schema.anything"), _state("snowflake_schema.low", "public")]
    reports = _plugin().reconcile_state(module, state)
    assert [r["forgotten"] for r in reports] == ["snowflake_schema.anything"]
    assert module["removed"] == [
        {"from": "snowflake_schema.anything", "lifecycle": {"destroy": False}}
    ]


def test_reconcile_adds_no_second_block_and_never_a_declared_address() -> None:
    module = _module(_contract())
    assert _plugin().reconcile_state(module, [_state(_PUBLIC_ADDRESS)]) == []
    module = _module(_contract(_expose(schema="CIRC")))
    declared = f"snowflake_schema.{_key('LIBRARY_DB', 'CIRC')}"
    assert _plugin().reconcile_state(module, [_state(declared)]) == []
    assert "removed" not in module


@pytest.mark.parametrize("announce", [True, False])
def test_the_engine_writes_the_block_for_apply_plan_and_diff(
    tmp_path, monkeypatch, announce
) -> None:
    path = tmp_path / "main.tf.json"
    path.write_text(build_module(_plugin(), _contract(_expose(schema="CIRC"))), encoding="utf-8")
    state = [_state("snowflake_schema.old")]
    monkeypatch.setattr(engine.runner, "tofu_state_resources", lambda *a, **k: state)
    engine._reconcile_with_state(
        _plugin(), path, str(tmp_path), {}, logging.getLogger("t"), announce=announce
    )
    assert _removed(json.loads(path.read_text(encoding="utf-8"))) == ["snowflake_schema.old"]


def test_reconcile_and_the_same_objects_pass_list_no_address_twice(tmp_path) -> None:
    """OpenTofu refuses a module with two ``removed`` blocks for one address."""
    path = tmp_path / "main.tf.json"
    module = _module(_contract())
    _plugin().reconcile_state(module, [_state("snowflake_schema.old")])
    path.write_text(json.dumps(module), encoding="utf-8")
    forgotten = {"snowflake_schema.old": "a.b", _PUBLIC_ADDRESS: "c.d", "snowflake_x.y": "e.f"}
    same_objects.follow(path, SameObjects(forgotten=forgotten, settled=False))
    listed = _removed(json.loads(path.read_text(encoding="utf-8")))
    assert sorted(listed) == sorted(forgotten)


def test_the_state_of_a_failed_create_is_read_by_its_id(tmp_path, monkeypatch) -> None:
    """The shape ``tofu show -json`` gives a tainted resource, as :func:`forget_in_state`
    reads it. After a failed create the provider stores the id and leaves the name and the
    database empty."""
    shown = {
        "values": {
            "root_module": {
                "resources": [
                    {
                        "address": "snowflake_schema.failed",
                        "mode": "managed",
                        "type": "snowflake_schema",
                        "name": "failed",
                        "tainted": True,
                        "values": {
                            "database": None,
                            "name": None,
                            "id": '"LIBRARY_DB"."PUBLIC"',
                        },
                    }
                ]
            }
        }
    }
    monkeypatch.setattr(
        engine.runner,
        "_run",
        lambda *a, **k: engine.runner.TofuResult("show-state", 0, json.dumps(shown), ""),
    )
    state = engine.runner.tofu_state_resources(str(tmp_path), env={})
    assert _plugin().reconcile_state(_module(_contract(_expose(schema="CIRC"))), state) == [
        {"forgotten": "snowflake_schema.failed"}
    ]


def test_a_forget_of_public_is_said_once(capsys) -> None:
    other = _key("A_B", "PUBLIC")
    maintained.say_forgotten(
        _plugin(), _contract(), [], [_PUBLIC_ADDRESS, f"snowflake_schema.{other}"]
    )
    said = " ".join(capsys.readouterr().out.split())
    assert said.count("PUBLIC") == 1
    assert "nothing is destroyed" in said
    maintained.say_forgotten(_plugin(), _contract(), [], [])
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------- the plan path


@pytest.fixture
def faked(tofu, monkeypatch):  # noqa: F811
    """``tofu`` faked so that a plan does what OpenTofu does with the module it is given: a
    state address with a ``removed`` block is forgotten, one the module lacks is destroyed."""
    database = f"snowflake_database.{_key('LIBRARY_DB')}"
    tofu["exists"] = set()
    state = [_state(database, "LIBRARY_DB"), _state(_PUBLIC_ADDRESS)]
    runner = engine.runner

    def planned(workdir: str) -> List[Any]:
        module = json.loads((Path(workdir) / "main.tf.json").read_text(encoding="utf-8"))
        declared = {f"{kind}.{key}" for kind, items in module["resource"].items() for key in items}
        listed = set(_removed(module))
        return [
            (item["address"], "forget" if item["address"] in listed else "delete")
            for item in state
            if item["address"] in listed or item["address"] not in declared
        ]

    def tofu_plan(workdir, *, out_file="tfplan", env=None):
        changes = planned(workdir)
        (Path(workdir) / out_file).write_bytes(b"saved plan")
        tofu["shown"] = {
            "resource_changes": [
                {
                    "address": address,
                    "mode": "managed",
                    "type": address.partition(".")[0],
                    "change": {"actions": [action], "before": {}, "after": None},
                }
                for address, action in changes
            ]
        }
        events: List[Dict[str, Any]] = [
            {
                "type": "planned_change",
                "change": {
                    "action": action,
                    "resource": {"addr": address, "resource_type": address.partition(".")[0]},
                },
            }
            for address, action in changes
        ]
        removed = sum(action == "delete" for _address, action in changes)
        events.append(
            {"type": "change_summary", "changes": {"add": 0, "change": 0, "remove": removed}}
        )
        return runner.TofuResult("plan", 0, "", "", events=events)

    monkeypatch.setattr(runner, "tofu_plan", tofu_plan)
    monkeypatch.setattr(runner, "tofu_state_list", lambda *a, **k: [r["address"] for r in state])
    monkeypatch.setattr(runner, "tofu_state_resources", lambda *a, **k: state)
    monkeypatch.setenv("COLUMNS", "2000")
    return tofu


def test_the_saved_plan_and_its_apply_both_forget_public(faked, tmp_path, capfd) -> None:
    """``fluid plan --tofu`` then ``fluid apply plan.json``, for a state that holds ``PUBLIC``
    and a contract that has left it."""
    contract = _contract(
        _expose(schema="CIRC", kind="table"),
        fluidVersion="0.7.7",
        kind="DataProduct",
        name="Loans",
        metadata={"layer": "Gold", "owner": {"team": "library"}},
    )
    out = tmp_path / "plan.json"

    record = engine.plan_with_opentofu(
        _args(tmp_path, contract=contract), logging.getLogger("t"), contract, str(out)
    )

    said = " ".join(capfd.readouterr().out.split())
    assert "+0 ~0 -0" in said and said.count("lets go of schema PUBLIC") == 1
    assert record["changes"] == {"add": 0, "change": 0, "remove": 0}
    shown = json.loads((tmp_path / record["showJson"]).read_text(encoding="utf-8"))
    assert [(c["address"], c["change"]["actions"]) for c in shown["resource_changes"]] == [
        (_PUBLIC_ADDRESS, ["forget"])
    ]

    plan = inject_digests({"contract": copy.deepcopy(contract), TOFU_PLAN_FIELD: record})
    out.write_text(json.dumps(plan), encoding="utf-8")

    assert main(["apply", str(out), "--yes"]) == 0

    said = " ".join(capfd.readouterr().out.split())
    assert "+0 ~0 -0" in said and said.count("lets go of schema PUBLIC") == 1
    assert faked["apply"] == 1


# ---------------------------------------------------------------------------- the guard


def _guarded(monkeypatch, contract, resources) -> None:
    addresses = [r["address"] for r in resources]
    monkeypatch.setattr(engine.runner, "tofu_state_list", lambda *a, **k: addresses)
    monkeypatch.setattr(engine.runner, "tofu_state_resources", lambda *a, **k: resources)

    class _Args:
        adopt_shared_container = False

    engine._guard_packaging_transitions(
        contract, "w", {}, _Args(), logging.getLogger("t"), plugin=_plugin()
    )


def test_schema_shared_is_not_blocked_by_public_in_state(monkeypatch) -> None:
    contract = _contract(packaging=_shared("schema"))
    # The guard alone, given the raw addresses, would block.
    assert detect_ownership_transitions(contract, [_PUBLIC_ADDRESS])
    _guarded(monkeypatch, contract, [_state(_PUBLIC_ADDRESS)])


def test_a_second_isolated_schema_after_the_forget_is_not_blocked(monkeypatch) -> None:
    contract = _contract(
        _expose(),
        _expose(schema="ZED", table="DUES", expose_id="dues"),
        packaging={"pool": "civic-pool", "containers": {"schema": "isolated"}},
    )
    table = f"snowflake_table.{_key('LIBRARY_DB', 'PUBLIC', 'LOANS')}"
    database = f"snowflake_database.{_key('LIBRARY_DB')}"
    state = [_state(database, "LIBRARY_DB"), _state(table, "LOANS", schema="PUBLIC")]
    _guarded(monkeypatch, contract, state)


def test_the_guard_still_blocks_another_schema_turned_shared(monkeypatch) -> None:
    contract = _contract(_expose(schema="CIRC"), packaging=_shared("schema"))
    with pytest.raises(engine.CLIError):
        _guarded(
            monkeypatch,
            contract,
            [_state(f"snowflake_schema.{_key('LIBRARY_DB', 'CIRC')}", "CIRC")],
        )


# ---------------------------------------------------------------------------- the hints


def test_a_database_without_public_gets_the_way_out() -> None:
    hints = _plugin().apply_failure_hints(
        "snowflake_table.t",
        "002003 (02000): SQL compilation error:\n"
        "Schema 'LIBRARY_DB.PUBLIC' does not exist or not authorized.",
    )
    assert len(hints) == 1
    assert "LIBRARY_DB" in hints[0] and "does not create" in hints[0]
    assert 'CREATE SCHEMA "LIBRARY_DB"."PUBLIC"' in hints[0]
    assert "another" in hints[0]


def test_a_tag_that_exists_in_a_shared_public_gets_both_ways_out() -> None:
    said = "002002 (42710): SQL compilation error:\nObject 'FLUID_DOMAIN' already exists."
    plugin = _plugin()
    hints = plugin.apply_failure_hints(
        "snowflake_tag.t", said, contract=_contract(packaging=_shared("database"))
    )
    assert len(hints) == 1
    assert "schema to shared" in hints[0] and "schema of its own" in hints[0]
    assert plugin.apply_failure_hints("snowflake_tag.t", said, contract=_contract()) == []


def test_the_engine_hands_the_hint_the_contract() -> None:
    class _Result:
        events = [
            {
                "type": "diagnostic",
                "diagnostic": {
                    "severity": "error",
                    "address": "snowflake_tag.t",
                    "summary": "Object 'X' already exists.",
                },
            }
        ]

    error = engine._apply_failure(
        _Result(), "w", _plugin(), _contract(packaging=_shared("database"))
    )
    assert any("schema of its own" in hint for hint in error.suggestions)


# ---------------------------------------------------------------------------- OpenTofu


_TOFU = shutil.which("tofu")


@pytest.mark.skipif(_TOFU is None, reason="needs the OpenTofu binary")
@pytest.mark.parametrize("tainted", [False, True], ids=["healthy", "tainted"])
def test_the_block_forgets_without_destroying(tmp_path, tainted) -> None:
    def tofu(*args: str) -> str:
        done = subprocess.run(
            [_TOFU, *args], cwd=tmp_path, capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stderr or done.stdout
        return done.stdout

    def write(**parts: Any) -> None:
        document = assemble_tofu_document(required_providers={}, **parts)
        (tmp_path / "main.tf.json").write_text(render_tofu_json(document), encoding="utf-8")

    write(resources={"terraform_data": {"public": {"input": "x"}}})
    tofu("init", "-input=false", "-no-color")
    tofu("apply", "-auto-approve", "-input=false", "-no-color")
    if tainted:
        tofu("taint", "terraform_data.public")
    write(resources={}, removed=["terraform_data.public", "terraform_data.never_there"])
    tofu("plan", "-out=p", "-input=false", "-no-color")
    changes = json.loads(tofu("show", "-json", "p"))["resource_changes"]
    assert [c["change"]["actions"] for c in changes] == [["forget"]]
    tofu("apply", "-input=false", "-no-color", "p")
    assert tofu("state", "list").strip() == ""


@pytest.mark.parametrize(
    ("name", "identity", "is_public"),
    [
        (None, '"LIBRARY_DB"."PUBLIC"', True),
        (None, '"odd "" name"."PUBLIC"', True),
        (None, '"LIBRARY_DB"."public"', False),
        (None, '"LIBRARY_DB"."B_PUBLIC"', False),
        (None, '"LIBRARY_DB"."CIRC"', False),
        (None, '"LIBRARY_DB"."x""."PUBLIC"', False),
        (None, "", False),
        (None, None, False),
        ("CIRC", '"LIBRARY_DB"."PUBLIC"', False),
        ("PUBLIC", '"LIBRARY_DB"."CIRC"', True),
    ],
)
def test_a_schema_whose_create_failed_is_known_by_its_id(name, identity, is_public) -> None:
    """A name that is set decides alone; without one the whole id does."""
    values = {} if identity is None else {"id": identity}
    failed = _state("snowflake_schema.failed", name, **values)
    module = _module(_contract(_expose(schema="CIRC")))
    assert bool(_plugin().reconcile_state(module, [failed])) is is_public


def test_the_guard_knows_a_failed_public_by_its_id(monkeypatch) -> None:
    contract = _contract(packaging=_shared("schema"))
    failed = _state(_PUBLIC_ADDRESS, None, id='"LIBRARY_DB"."PUBLIC"')
    _guarded(monkeypatch, contract, [failed])
